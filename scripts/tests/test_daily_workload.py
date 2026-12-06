import asyncio
import json
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "perf"))
import daily_workload
from terminal_poll import bench_chat


def fixture(tmp_path, *, bad=None):
    data = tmp_path / "data"
    chat = bench_chat(data, 0) / "chat.md"
    chat.parent.mkdir(parents=True)
    chat.write_text("# Synthetic\n", encoding="utf-8")
    title = ""
    sockets = {"opened": 0, "closed": 0}

    def response(request):
        nonlocal title
        path = request.url.path
        if path == "/api/terminal/state":
            body = {"token": "test-token"}
        elif path == "/api/terminal/tabs":
            body = {"tabs": {} if bad == "tabs" else {
                "fake": {"chat": {}, "agent_id": "cc-00000000"},
                "sleeping": {"chat": {} if bad == "link" else None, "agent_id": ""},
            }}
        elif path == "/api/terminal/sessions":
            if bad == "http":
                return httpx.Response(503, json={})
            body = {"sessions": [{"id": "fake"}, {"id": "sleeping"}]}
        elif path.endswith("/excerpts"):
            entries = [row.split(": ", 1)[1] for row in chat.read_text().splitlines() if row.startswith("**User**: ")]
            body = {"kind": "messages", "last": [{"text": line} for line in ([] if bad == "chat" else entries)]}
        elif path.endswith("/update"):
            title = json.loads(request.content)["title"]
            body = {"task": {"title": title}}
        elif path == "/api/tasks/tk_00000000":
            body = {"metadata": {"title": "" if bad == "task" else title}}
        else:
            raise AssertionError(path)
        return httpx.Response(200, json=body)

    class Socket:
        async def send(self, data):
            self.data = json.loads(data)["data"]

    @asynccontextmanager
    async def connect(uri, **kwargs):
        assert uri == "ws://127.0.0.1:1234/ws/terminal/fake?token=test-token"
        sockets["opened"] += 1
        socket = Socket()
        try:
            yield socket
        finally:
            sockets["closed"] += 1

    async def echo(socket, mark):
        if bad == "echo":
            raise RuntimeError("missing echo")
        prefix, suffix = mark.decode().split("-", 1)
        assert f"'{prefix}' '{suffix}'" in socket.data
        assert mark.decode() not in socket.data

    return data, sockets, response, connect, echo


@pytest.fixture(autouse=True)
def scale_polls(monkeypatch):
    # The real workload uses 2- and 5-second intervals. Leave headroom
    # for scheduler jitter at subsecond test scales.
    monkeypatch.setattr(daily_workload, "ROUTES", {
        "/api/terminal/sessions": 30, "/api/terminal/tabs": 40,
    })


def run(tmp_path, bad=None):
    data, sockets, response, connect, echo = fixture(tmp_path, bad=bad)

    async def work():
        base = "http://127.0.0.1:1234"
        async with httpx.AsyncClient(base_url=base, transport=httpx.MockTransport(response)) as api:
            return await daily_workload.measure(
                api, base, data, ["fake"], duration=1.2, minute=0.2, clients=3,
                expected_links={"fake": "cc-00000000", "sleeping": ""},
                connector=connect, receive_echo=echo,
            )

    return asyncio.run(work()), sockets


def test_planned_and_completed_mixed_work_are_counted(tmp_path):
    result, sockets = run(tmp_path)
    totals = result["totals"]
    assert result["ok"], (result["violations"], result["missing"])
    assert len(result["minutes"]) == 6
    assert totals["planned"] == totals["attempted"] == totals["completed"]
    assert totals["planned"] == {"sessions": 36, "tabs": 27, "chat_append": 6,
                                  "task_edit": 6, "pty_connect": 2, "pty_echo": 2}
    assert totals["payload_items"]["sessions"] == 72
    assert totals["payload_bytes"]["tabs"] > 0
    assert sockets == {"opened": 2, "closed": 2}
    for route in ("sessions", "tabs"):
        samples = [value for minute in result["minutes"] for value in minute["poll_samples_ms"][route]]
        assert len(samples) == totals["completed"][route]
        assert totals["latency_ms"][route]["max"] == max(samples)
        assert all(minute["latency_ms"][route]["max"] == max(minute["poll_samples_ms"][route])
                   for minute in result["minutes"])
        assert totals["failure_latency_ms"][route]["max"] is None


@pytest.mark.parametrize(("bad", "operation"), [
    ("tabs", "tabs"), ("link", "tabs"), ("chat", "chat_append"), ("task", "task_edit"),
    ("echo", "pty_echo"), ("http", "sessions"),
])
def test_payload_and_transport_errors_have_distinct_evidence(tmp_path, bad, operation):
    result, sockets = run(tmp_path, bad)
    totals = result["totals"]
    assert not result["ok"]
    assert totals["errors"][operation] > 0
    details = result["missing"] if bad in ("echo", "http") else result["violations"]
    assert any(f": {operation}:" in detail for detail in details)
    assert totals["completed"][operation] == 0
    assert totals["attempted"][operation] == totals["errors"][operation]
    assert totals["latency_ms"][operation]["max"] is None
    assert totals["failure_latency_ms"][operation]["max"] >= 0
    if operation in ("sessions", "tabs"):
        assert all(not minute["poll_samples_ms"][operation] for minute in result["minutes"])
    assert sockets["opened"] == sockets["closed"]



def test_raw_samples_are_bounded_without_truncating_statistics(tmp_path, monkeypatch):
    monkeypatch.setattr(daily_workload, "RAW_POLLS_PER_ROUTE", 2)
    result, _ = run(tmp_path)
    for route in ("sessions", "tabs"):
        assert sum(len(minute["poll_samples_ms"][route]) for minute in result["minutes"]) == 2
        assert result["totals"]["completed"][route] > 2
        assert result["totals"]["latency_ms"][route]["max"] is not None
