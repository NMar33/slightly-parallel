"""Open-arrival replay from aggregate workload counts."""

import asyncio
import math
import random
import re
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal, Protocol
from urllib.parse import urlsplit

import httpx
import websockets
from profile_support import WrongPayload, require, response_body
from websockets.typing import Origin

# (aggregate label, ordinary hour, peak hour, five-minute restart). The source
# describes response completion rates. Offered arrival rates are our proxy.
MIX: tuple[tuple[str, int, int, int], ...] = (
    ("pane_pos", 1595, 5271, 68), ("terminal_sessions", 1237, 1119, 36),
    ("sessions", 708, 705, 54), ("monitor", 695, 688, 51),
    ("messages_waiting", 683, 681, 52), ("tabs", 634, 608, 38),
    ("time_summary", 240, 240, 20), ("focus_status", 238, 237, 16),
    ("identity", 174, 202, 30), ("timers", 119, 120, 10),
    ("message_send", 85, 97, 16), ("inbox", 87, 98, 8), ("turns", 64, 66, 6),
    ("terminal_telemetry", 60, 60, 5), ("message_detail", 42, 49, 8),
    ("screen_capture", 0, 13, 37), ("prefs", 0, 15, 2), ("focus_pulse", 0, 6, 11),
    ("input_state", 0, 4, 8), ("messages_list", 6, 3, 1), ("settings", 0, 7, 3),
    ("usage_refresh", 4, 4, 0), ("capture_marks", 6, 0, 0), ("test_queue", 2, 4, 0),
    ("chat_notes", 3, 1, 2), ("unclassified", 0, 2, 3), ("note_write", 1, 0, 4),
    ("health", 0, 0, 5), ("task_update", 1, 2, 1), ("static", 1, 3, 0),
    ("terminal_messages", 1, 2, 1), ("ping", 0, 0, 1), ("example", 0, 0, 1),
    ("commit", 0, 0, 1), ("marks", 0, 0, 1), ("notes", 0, 1, 0),
    ("schema", 0, 1, 0), ("snapshot", 0, 0, 1), ("tasks", 0, 1, 0),
    ("task_detail", 0, 1, 0), ("terminal_state", 0, 0, 1), ("task_report", 0, 1, 0),
)
NON_HTTP = ("capture", "rebuild_proxy", "terminal_output")
# What changes a file or a terminal; plan_reads leaves these out.
WRITES = (*NON_HTTP, "message_send", "task_update", "focus_pulse", "terminal_telemetry")
# An operation outside the measured mix may be a route itself: "GET /api/tasks/{task}/work", with the
# targets' {agent}, {project}, {tab} and {task}. The name stays the same whatever the ids are.
ASKED = "GET "
REQUEST_TIMEOUT_S = 30
COLD_REQUEST_TIMEOUT_S = 70
TERMINAL_DRAIN_S = 2
TERMINAL_POLL_S = 0.05
CAPTURE_READBACK_TIMEOUT_S = 10
CAPTURE_READBACK_POLL_S = 0.25
# Reconstructed first request starts by subtracting response time from each
# recorded completion offset. The rest remain synthetic open arrivals.
COLD_FIRST = {"health": 2.588100, "tabs": 4.539140, "terminal_sessions": 0.296970}


@dataclass(frozen=True)
class Window:
    duration: int
    bucket_counts: tuple[int, ...]
    column: Literal[1, 2, 3]
    origin: str
    captures: int
    full_publications: int
    output_attempts: int
    output_bytes: int


# The nearest estimated aligned 90 seconds to the average hourly rate.
# The second minute contributes round-half-up of half its count; ties use the
# earlier interval. Hourly route shares stand in for unobserved slice shares.
WINDOWS = {
    "ordinary": Window(90, (112, 55), 1, "minute 25 plus first half of minute 26 (112, 110)", 2, 3, 219, 109_221),
    "peak": Window(90, (184, 75), 2, "minute 24 plus first half of minute 25 (184, 149)", 2, 3, 228, 105_807),
    "cold": Window(300, (125, 126, 95, 79, 77), 3, "starting from application readiness", 11, 11, 1874, 205_829),
}


@dataclass(frozen=True)
class Event:
    offset_s: float
    bucket: int
    operation: str
    amount: int = 0
    number: int = 0


@dataclass(frozen=True)
class Observation:
    status: int | None = None
    payload_bytes: int = 0
    proxy: bool = False


def apportion(total: int, weights: Sequence[int]) -> list[int]:
    """Largest remainder, stable order for ties, no floating-point rounding."""
    base = sum(weights)
    pieces = [divmod(total * weight, base) for weight in weights]
    out = [piece[0] for piece in pieces]
    for index in sorted(range(len(weights)), key=lambda i: (-pieces[i][1], i))[:total - sum(out)]:
        out[index] += 1
    return out


def source_counts(window: Window) -> dict[str, int]:
    return {operation: (ordinary, peak, cold)[window.column - 1]
            for operation, ordinary, peak, cold in MIX}


def plan(name: str) -> list[Event]:
    window = WINDOWS[name]
    weights = source_counts(window)
    counts = apportion(sum(window.bucket_counts), list(weights.values()))
    operations = [operation for operation, count in zip(weights, counts, strict=True) for _ in range(count)]
    random.Random(window.column).shuffle(operations)
    pinned = COLD_FIRST if name == "cold" else {}
    for operation in pinned:
        operations.remove(operation)
    events = [Event(offset, 0, operation, number=index)
              for index, (operation, offset) in enumerate(pinned.items())]
    cursor = len(events)
    for minute, count in enumerate(window.bucket_counts):
        span = min(60, window.duration - minute * 60)
        regular_count = count - (len(pinned) if minute == 0 else 0)
        for index in range(regular_count):
            offset = minute * 60 + span * (index + 0.5) / regular_count
            # Delay further occurrences of pinned routes until after their
            # first arrival without changing this bucket's total.
            slot = next(i for i, route in enumerate(operations) if offset >= pinned.get(route, 0))
            events.append(Event(offset, minute, operations.pop(slot), number=cursor))
            cursor += 1

    def spread(operation, count, total_bytes=0):
        if not count:
            return
        unit, remainder = divmod(total_bytes, count)
        # At restart only four contained minute buckets carried output data.
        began = 30 if name == "cold" and operation == "terminal_output" else 0
        span = window.duration - 2 * began
        for index in range(count):
            offset = began + span * (index + 0.5) / count
            extra = ((index + 1) * remainder // count) - (index * remainder // count)
            events.append(Event(offset, int(offset // 60), operation, unit + extra, index))

    spread("capture", window.captures)
    spread("rebuild_proxy", max(0, window.full_publications - window.captures))
    spread("terminal_output", window.output_attempts, window.output_bytes)
    return sorted(events, key=lambda event: event.offset_s)


def plan_reads(name: str) -> list[Event]:
    """The window's reads at their own moments: the same polls while nothing changes."""
    return [event for event in plan(name) if event.operation not in WRITES]


_KEYS = ("planned", "started", "completed", "missed", "errors", "proxy", "bytes", "arrived_late")


def summarize(values: list[float]) -> dict[str, float]:
    ordered = sorted(values)
    p50 = (ordered[(len(ordered) - 1) // 2] + ordered[len(ordered) // 2]) / 2
    return {"p50": round(p50, 3), "p95": round(ordered[math.ceil(0.95 * len(ordered))-1], 3),
            "max": round(ordered[-1], 3)}


async def execute(
    events: Sequence[Event],
    *,
    duration: float,
    dispatch: Callable[[Event], Awaitable[Observation]],
    started: float | None = None,
    max_in_flight: int = 64,
    request_timeout: float = REQUEST_TIMEOUT_S,
    late_after: float = 0.25,
) -> dict:
    """Dispatch arrivals independently; drop and count arrivals above the concurrency cap."""
    if (not math.isfinite(duration) or duration <= 0 or max_in_flight < 1
            or not math.isfinite(request_timeout) or request_timeout <= 0
            or any(not 0 <= event.offset_s < duration or event.bucket < 0 for event in events)):
        raise ValueError("invalid replay schedule or bounds")
    loop = asyncio.get_running_loop()
    start = loop.time() if started is None else started
    counts: dict[str, Counter] = defaultdict(Counter)
    raw_counts: dict[int, dict[str, Counter]] = defaultdict(lambda: defaultdict(Counter))
    totals: dict[str, list[float]] = defaultdict(list)
    by_bucket: dict[int, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    status: dict[str, Counter] = defaultdict(Counter)
    timed_out: Counter[str] = Counter()
    first: dict[str, dict[str, float]] = {}
    first_valid_completion: dict[str, dict[str, float]] = {}
    first_outcomes: dict[str, dict[str, float | str]] = {}
    violations: list[str] = []
    missing: list[str] = []
    active: set[asyncio.Task[None]] = set()
    peak = 0

    def count(event: Event, key: str, value: int = 1):
        counts[event.operation][key] += value
        raw_counts[event.bucket][event.operation][key] += value

    def detail(target: list[str], value: str) -> None:
        if len(target) < 32:
            target.append(value)

    async def run(event: Event, first_offered: bool):
        began = loop.time()
        count(event, "started")
        try:
            async with asyncio.timeout(request_timeout):
                observed = await dispatch(event)
            if observed.status is not None:
                status[event.operation][observed.status] += 1
                if not (200 <= observed.status < 300 or observed.status == 304):
                    raise WrongPayload(f"unexpected HTTP status {observed.status}")
        except Exception as exc:  # noqa: BLE001 — retain partial operation evidence
            count(event, "errors")
            if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
                timed_out[event.operation] += 1
            if first_offered:
                first_outcomes[event.operation]["outcome"] = "failed"
            detail(violations if isinstance(exc, WrongPayload) else missing,
                   f"{event.operation}: {type(exc).__name__}: {exc}")
        else:
            count(event, "completed")
            count(event, "bytes", observed.payload_bytes)
            if first_offered:
                first_outcomes[event.operation]["outcome"] = "proxy" if observed.proxy else "completed"
            if observed.proxy:
                count(event, "proxy")
            if observed.status is not None and not observed.proxy:
                finished = loop.time()
                elapsed = (finished - began) * 1000
                totals[event.operation].append(elapsed)
                by_bucket[event.bucket][event.operation].append(elapsed)
                timing = {"latency_ms": round(elapsed, 3), "since_ready_ms": round((finished - start) * 1000, 3),
                          "offered_offset_s": event.offset_s}
                first_valid_completion.setdefault(event.operation, timing)
                if first_offered:
                    first[event.operation] = timing

    async with asyncio.TaskGroup() as group:
        for event in sorted(events, key=lambda item: item.offset_s):
            first_offered = event.operation not in first_outcomes
            if first_offered:
                first_outcomes[event.operation] = {"offered_offset_s": event.offset_s, "outcome": "planned"}
            count(event, "planned")
            due = start + event.offset_s
            await asyncio.sleep(max(0, due - loop.time()))
            lag = loop.time() - due
            if lag > late_after:
                count(event, "arrived_late")
            if loop.time() >= start + duration or len(active) >= max_in_flight:
                count(event, "missed")
                if first_offered:
                    first_outcomes[event.operation]["outcome"] = "missed"
                detail(missing, f"{event.operation}: arrival outside available dispatch capacity")
                continue
            task = group.create_task(run(event, first_offered))
            active.add(task)
            task.add_done_callback(active.discard)
            peak = max(peak, len(active))
        await asyncio.sleep(max(0, start + duration - loop.time()))

    def rows(values):
        return {name: {key: keys[key] for key in _KEYS} for name, keys in sorted(values.items())}

    def pooled(values):
        samples = [value for durations in values.values() for value in durations]
        return {**summarize(samples), "n": len(samples)} if samples else {}

    return {"counts": rows(counts), "latency_ms": {name: summarize(values) for name, values in totals.items()},
            "http_latency_ms": pooled(totals),
            "latency_boundary": "client wall from dispatch to validated response; scored HTTP only",
            "buckets": {bucket: {"counts": rows(values), "http_latency_ms": pooled(by_bucket[bucket]),
                                 "latency_ms": {name: summarize(seq) for name, seq in by_bucket[bucket].items()}}
                        for bucket, values in sorted(raw_counts.items())},
            "first": first, "first_valid_completion": first_valid_completion, "first_outcomes": first_outcomes,
            "status": {name: dict(codes) for name, codes in status.items()},
            "timed_out": dict(timed_out), "peak_in_flight": peak,
            "duration_s": duration, "actual_s": loop.time() - start, "violations": violations, "missing": missing}


class TerminalOutput(Protocol):
    def __call__(self, size: int, /, *, marker: str, sequence: int) -> Awaitable[None]: ...


@dataclass(frozen=True)
class Targets:
    project: str
    agent: str
    recipient: str
    task: str
    transcript: Path
    pane: str
    expected_links: Mapping[str, str]
    terminal_output: TerminalOutput
    session_id: str
    message_id: str = "msg_00000000"
    initial_turns: int | None = None
    capture_at: datetime | None = None
    subscribers: int = 1
    # Told each captured turn's number and time once it is in the transcript.
    on_capture: Callable[[int, datetime], None] | None = None


_CONTROL = re.compile(rb"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*\x07|[@-_])")


class TerminalReceipt:
    def __init__(self, api, targets, request, marker):
        self.api, self.targets, self.request, self.marker = api, targets, request, marker
        self.stack = AsyncExitStack()
        self.lock = asyncio.Lock()
        self.tasks: list[asyncio.Task[None]] = []
        self.received = [0] * targets.subscribers
        self.frames = [0] * targets.subscribers
        self.receipt_ids: list[set[int]] = [set() for _ in range(targets.subscribers)]
        self.emitted_ids: set[int] = set()
        self.emitted = 0

    async def subscribe(self):
        async with self.lock:
            if self.tasks:
                return
            token = response_body(await self.request("GET", "/api/terminal/state"))["token"]
            base = str(self.api.base_url).rstrip("/")
            cookie = "; ".join(f"{key}={value}" for key, value in self.api.cookies.items())
            uri = f"{base.replace('http:', 'ws:')}/ws/terminal/{self.targets.pane}?token={token}"

            marker = self.marker.encode()
            tag = re.compile(rb"M" + marker + rb"([0-9]{6})\.")

            async def receive(ws, slot):
                tail = b""
                async for frame in ws:
                    if isinstance(frame, bytes):
                        self.frames[slot] += 1
                        visible = _CONTROL.sub(b"", frame).replace(b"\r", b"").replace(b"\n", b"")
                        self.received[slot] += visible.count(marker)
                        combined = tail + visible
                        self.receipt_ids[slot].update(int(match) for match in tag.findall(combined))
                        tail = combined[-8:]

            for slot in range(self.targets.subscribers):
                ws = await self.stack.enter_async_context(websockets.connect(
                    uri, origin=Origin(base), additional_headers={"Cookie": cookie}, proxy=None,
                ))
                self.tasks.append(asyncio.create_task(receive(ws, slot)))

    async def output(self, size, sequence):
        await self.subscribe()
        await self.targets.terminal_output(size, marker=self.marker, sequence=sequence)
        self.emitted_ids.add(sequence)
        self.emitted += size

    async def close(self):
        # Let already-issued output drain without extending offered HTTP arrivals.
        end = asyncio.get_running_loop().time() + TERMINAL_DRAIN_S
        while any(self.emitted_ids - received for received in self.receipt_ids):
            if asyncio.get_running_loop().time() >= end:
                break
            await asyncio.sleep(TERMINAL_POLL_S)
        for task in self.tasks:
            task.cancel()
        results = await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.stack.aclose()
        return {"emitted_marker_bytes": self.emitted, "received_marker_bytes": self.received,
                "received_binary_frames": self.frames, "subscriber_count": self.targets.subscribers,
                "emitted_sequences": len(self.emitted_ids),
                "observed_sequences": [len(self.emitted_ids & received) for received in self.receipt_ids],
                "missing_sequences": [len(self.emitted_ids - received) for received in self.receipt_ids],
                "marker": self.marker,
                "subscriber_failures": sum(isinstance(result, Exception) for result in results)}


def mini_plan() -> tuple[float, list[Event]]:
    operations = ("health", "tabs", "pane_pos", "terminal_sessions", "turns", "sessions",
                  "monitor", "messages_waiting", "message_send", "capture", "terminal_output")
    return 3, [Event(0.2 * index, 0, name, 128 if name == "terminal_output" else 0, index)
               for index, name in enumerate(operations)]


async def replay(
    api: httpx.AsyncClient,
    name: str,
    *,
    targets: Targets,
    started: float | None = None,
    mini: bool = False,
    request=None,
    schedule: tuple[float, Sequence[Event]] | None = None,
    request_timeout_s: float | None = None,
    capture_timeout_s: float = CAPTURE_READBACK_TIMEOUT_S,
) -> dict:
    """Replay against a pre-seeded scratch server with no preliminary HTTP reads.

    ``schedule`` (seconds and arrivals) takes the place of the window's own plan,
    ``request_timeout_s`` that of its limit for one request.
    """
    base = str(api.base_url)
    if urlsplit(base).hostname != "127.0.0.1" or not 1 <= targets.subscribers <= 4:
        raise ValueError("replay requires a scratch loopback client and one to four subscribers")
    if name == "cold" and started is None:
        raise ValueError("cold replay must start at readiness on a newly started server")
    window = WINDOWS[name]
    duration, events = schedule or (mini_plan() if mini else (window.duration, plan(name)))
    request = api.request if request is None else request
    receipt = TerminalReceipt(api, targets, request, {"cold": "Q", "ordinary": "X", "peak": "Z"}[name])
    turn = targets.initial_turns
    capture_lock = asyncio.Lock()
    proxy_routes: Counter[str] = Counter()
    verified_messages: set[str] = set()
    etags: dict[str, str] = {}

    simple = {
        "monitor": "/api/monitor/now", "messages_waiting": "/api/messages/waiting",
        "time_summary": "/api/time/summary", "focus_status": "/api/time/auto",
        "timers": "/api/time/running", "prefs": "/api/prefs", "settings": "/api/settings",
        "health": "/api/health",
        "ping": "/api/agents/ping-status", "example": "/api/example", "marks": "/api/marks",
        "notes": "/api/notes/list", "schema": "/api/schema", "snapshot": "/api/snapshot",
        "tasks": "/api/tasks", "task_detail": f"/api/tasks/{targets.task}",
        "terminal_state": "/api/terminal/state", "messages_list": "/api/messages",
    }
    # Historical labels alone do not identify these routes or request bodies.
    # Keep their offered arrival and name, but exclude substitutes from scores.
    substitute = {
        "identity": f"/api/agent/{targets.agent}", "chat_notes": "/api/notes/list",
        "note_write": "/api/notes/list", "usage_refresh": "/api/usage/limits",
        "capture_marks": "/api/marks", "commit": "/api/health",
        "task_report": f"/api/tasks/{targets.task}", "static": "/api/health",
        "unclassified": "/api/health", "terminal_messages": "/api/messages/waiting",
        "test_queue": "/api/health",
    }

    async def read(method, path, **kwargs):
        response = await request(method, path, **kwargs)
        if not response.is_success:
            return response, None
        return response, response_body(response)

    async def capture(marker):
        nonlocal turn
        async with capture_lock:
            if turn is None:
                with targets.transcript.open(encoding="utf-8") as fh:
                    turn = sum(line.startswith("## Turn ") for line in fh)
            turn += 1
            at = datetime.now() if targets.capture_at is None else targets.capture_at + timedelta(seconds=turn)
            with targets.transcript.open("a", encoding="utf-8") as fh:
                fh.write(f"\n## Turn {turn} · {at.isoformat(timespec='seconds')}\n"
                         f"**User**: {marker}\n**Agent**: Synthetic replay answer.\n")
            if targets.on_capture is not None:
                # Off the loop: it may wait for the disk, and arrivals must not wait with it.
                await asyncio.to_thread(targets.on_capture, turn, at)
        limit = asyncio.get_running_loop().time() + capture_timeout_s
        while True:
            _, data = await read("GET", "/api/sessions", params={"agent_id": targets.agent, "q": marker})
            if data and any(row.get("agent_id") == targets.agent and row.get("matches", 0) > 0
                            for row in data.get("sessions", [])):
                return Observation()
            if asyncio.get_running_loop().time() >= limit:
                raise TimeoutError("capture marker did not reach the published sessions view")
            await asyncio.sleep(CAPTURE_READBACK_POLL_S)

    async def dispatch(event: Event) -> Observation:
        operation = event.operation
        marker = f"Synthetic replay {name} {event.number:08d}"
        if operation == "terminal_output":
            await receipt.output(event.amount, event.number)
            return Observation(payload_bytes=event.amount, proxy=True)
        if operation == "capture":
            return await capture(marker)
        if operation == "rebuild_proxy":
            targets.transcript.touch()
            return Observation(proxy=True)
        terminal = f"/api/terminal/sessions/{targets.pane}"
        method, parameters = "GET", {}
        proxy = operation in substitute
        if operation in ("pane_pos", "input_state"):
            path = terminal + ("/pos" if operation == "pane_pos" else "/input-line")
        elif operation == "screen_capture":
            method, path, parameters = "POST", terminal + "/capture", {"json": {"mode": "screen"}}
        elif operation == "terminal_sessions":
            path = "/api/terminal/sessions"
        elif operation == "tabs":
            path = "/api/terminal/tabs"
        elif operation == "sessions":
            path = "/api/sessions"
        elif operation == "turns":
            path, parameters = "/api/sessions/turns", {"params": {"ids": targets.session_id}}
        elif operation == "inbox":
            proxy = True
            path, parameters = "/api/messages", {"params": {"agent_id": targets.recipient}}
        elif operation == "message_send":
            proxy = True
            method, path, parameters = "POST", "/api/messages", {
                "json": {"to": targets.recipient, "text": marker},
            }
        elif operation == "message_detail":
            path = f"/api/messages/{targets.message_id}"
        elif operation == "task_update":
            method, path, parameters = "POST", f"/api/tasks/{targets.task}/update", {
                "json": {"actor": "operator", "title": marker},
            }
        elif operation == "focus_pulse":
            method, path, parameters = "POST", "/api/time/auto/beat", {"json": {"project": targets.project}}
        elif operation == "terminal_telemetry":
            method, path, parameters = "POST", "/api/terminal/log", {
                "json": {"rows": [{"t": int(datetime.now().timestamp() // 60) * 60}], "page": "synthetic-replay"},
            }
        elif operation.startswith(ASKED):
            path = operation.removeprefix(ASKED).format(
                agent=targets.agent, project=targets.project, tab=targets.pane, task=targets.task)
        else:
            path = substitute[operation] if proxy else simple[operation]
        etag = etags.get(operation)
        conditional_pct = {"ordinary": 9, "peak": 6, "cold": 6}[name]
        conditional = False
        if method == "GET" and not proxy and etag and event.number % 100 < conditional_pct:
            parameters["headers"] = {"If-None-Match": etag}
            conditional = True
        response, body = await read(method, path, **parameters)
        if response.status_code == 304:
            require(conditional, "304 without a previously validated response and a conditional request")
        if body is not None:
            if operation == "health":
                require(body.get("ok") is True and not body.get("degraded"), "scratch server health was degraded")
            elif operation == "pane_pos":
                require(all(key in body for key in ("history", "cursor", "rows")), "pane position missing coordinates")
            elif operation == "terminal_sessions":
                rows = body.get("sessions", [])
                require(len(rows) == len(targets.expected_links)
                        and {row.get("id") for row in rows} == targets.expected_links.keys(), "terminal IDs differed")
            elif operation == "tabs":
                tabs = body.get("tabs", {})
                require(tabs.keys() == targets.expected_links.keys()
                        and all(tabs[sid].get("agent_id") == agent for sid, agent in targets.expected_links.items()),
                        "terminal links differed")
            elif operation == "turns":
                require(bool(body.get("turns", {}).get(targets.session_id)), "the seeded session had no turns")
            elif operation == "sessions":
                require(any(row.get("project") == targets.project for row in body.get("sessions", [])),
                        "dashboard omitted the seeded project")
            elif operation == "message_detail":
                require(body.get("message", {}).get("id") == targets.message_id, "message details returned another ID")
            elif operation == "screen_capture":
                require(body.get("kind") in ("messages", "lines") or isinstance(body.get("text"), str),
                        "terminal capture omitted text and excerpts")
            elif operation == "input_state":
                require(body.get("readable") is True, "scratch terminal input state was unreadable")
            elif operation == "message_send":
                row = body.get("message", {})
                message_id = row.get("id")
                require(isinstance(message_id, str) and row.get("from_agent") == "operator"
                        and row.get("to_agent") == targets.recipient and row.get("text") == marker,
                        "message acknowledgement differed")
                verified_messages.add(message_id)
            elif operation == "task_update":
                require(body.get("task", {}).get("title") == marker, "task update acknowledgement differed")
            if method == "GET" and (tag := response.headers.get("etag")):
                etags[operation] = tag
        if proxy:
            proxy_routes[operation] += 1
        return Observation(response.status_code, len(response.content), proxy)

    if request_timeout_s is None:
        request_timeout_s = COLD_REQUEST_TIMEOUT_S if name == "cold" and not mini else REQUEST_TIMEOUT_S
    try:
        result = await execute(events, duration=duration, dispatch=dispatch, started=started,
                               request_timeout=request_timeout_s)
    finally:
        transport = await receipt.close()
    emitted = transport["emitted_marker_bytes"]
    if emitted and (transport["subscriber_failures"] or any(transport["missing_sequences"])):
        result["missing"].append("terminal output acknowledgement was incomplete")
    represented = {event.operation for event in events} - set(NON_HTTP)
    sources = source_counts(window)
    omitted = {op: count for op, count in sources.items() if count and op not in represented}
    source_total = sum(sources.values())
    result.update(window=name, mini=mini, source_window=window.origin, terminal_transport=transport,
                  proxy_routes=dict(proxy_routes), message_acknowledgements=len(verified_messages),
                  last_turn_number=turn,
                  represented_operations=sorted(represented),
                  omitted_operations=omitted, omitted_source_requests=sum(omitted.values()),
                  omitted_source_pct=round(100 * sum(omitted.values()) / source_total, 2))
    return result
