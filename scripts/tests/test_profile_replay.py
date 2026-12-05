import asyncio
import sys
from collections import Counter
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "perf"))
import profile_replay as replay


def test_window_plan_preserves_buckets_and_total_payload():
    expected = {"ordinary": [112, 55], "peak": [184, 75], "cold": [125, 126, 95, 79, 77]}
    for name, counts in expected.items():
        window = replay.WINDOWS[name]
        events = replay.plan(name)
        http = [event for event in events if event.operation not in replay.NON_HTTP]
        assert len(http) == sum(counts)
        assert Counter(event.bucket for event in http) == dict(enumerate(counts))
        assert all(0 <= item.offset_s < window.duration for item in events)
        output = [event for event in events if event.operation == "terminal_output"]
        assert len(output) == window.output_attempts
        assert sum(event.amount for event in output) == window.output_bytes


def test_cold_first_arrivals_are_pinned_separately_from_completion():
    events = replay.plan("cold")
    for operation, offset in replay.COLD_FIRST.items():
        assert min(event.offset_s for event in events if event.operation == operation) == offset


def test_open_scheduler_reports_overload_without_serializing_or_extending_arrivals():
    async def run():
        overlap = 0
        release = asyncio.Event()

        async def dispatch(event):
            nonlocal overlap
            overlap += 1
            if overlap == 2:
                release.set()
            await release.wait()
            await asyncio.sleep(0.035)
            return replay.Observation(status=200, payload_bytes=4)

        events = [replay.Event(offset, 0, "route") for offset in (0, 0, 0.01, 0.08)]
        result = await replay.execute(events, duration=0.15, dispatch=dispatch, max_in_flight=2)
        assert overlap == 3
        assert result["counts"]["route"] == {
            "planned": 4, "started": 3, "completed": 3, "missed": 1, "errors": 0, "proxy": 0,
            "bytes": 12, "arrived_late": 0,
        }
        assert result["latency_ms"]["route"]["p95"] >= 35
        assert result["missing"] and not result["violations"]

    asyncio.run(run())


def test_wrong_payload_and_timeout_are_distinct_from_success_and_proxy():
    async def run():
        async def dispatch(event):
            if event.operation == "wrong":
                raise replay.WrongPayload("specific assertion")
            if event.operation == "timeout":
                await asyncio.sleep(1)
            return replay.Observation(status=200, proxy=event.operation == "proxy")

        events = [replay.Event(0, 0, name) for name in ("wrong", "timeout", "actual", "proxy")]
        result = await replay.execute(events, duration=0.04, request_timeout=0.02, dispatch=dispatch)
        assert result["counts"]["wrong"]["errors"] == 1 and result["violations"]
        assert result["counts"]["timeout"]["errors"] == 1 and result["missing"]
        assert "actual" in result["latency_ms"] and "proxy" not in result["latency_ms"]
        assert result["counts"]["proxy"]["proxy"] == 1
        assert result["http_latency_ms"]["n"] == 1
        assert result["buckets"][0]["http_latency_ms"]["n"] == 1

    asyncio.run(run())



def test_redrawn_terminal_bytes_cannot_confirm_a_missing_sequence(monkeypatch):
    async def run():
        frames = asyncio.Queue()

        class Socket:
            async def __aiter__(self):
                while True:
                    yield await frames.get()

        @asynccontextmanager
        async def connect(*_args, **_kwargs):
            yield Socket()

        async def emit(size, marker, sequence):
            if sequence == 7:
                frames.put_nowait(b"MZ000")
                frames.put_nowait(b"007." + b"Z" * size)
                frames.put_nowait(b"MZ000007." + b"Z" * size)

        async def request(*_args):
            return httpx.Response(200, json={"token": "fake"}, request=httpx.Request("GET", "http://127.0.0.1"))

        api = SimpleNamespace(base_url="http://127.0.0.1", cookies={})
        targets = SimpleNamespace(subscribers=1, pane="fake-pane", terminal_output=emit)
        monkeypatch.setattr(replay.websockets, "connect", connect)
        monkeypatch.setattr(replay, "TERMINAL_DRAIN_S", 0.001)
        receipt = replay.TerminalReceipt(api, targets, request, "Z")
        await receipt.output(128, 7)
        await receipt.output(128, 8)
        result = await receipt.close()
        assert result["received_marker_bytes"][0] >= result["emitted_marker_bytes"]
        assert result["emitted_sequences"] == 2
        assert result["observed_sequences"] == [1]
        assert result["missing_sequences"] == [1]

    asyncio.run(run())


def test_profile_server_waits_for_readiness_without_bootstrap_http(tmp_path, monkeypatch):
    import time

    import terminal_poll

    class FakeProcess:
        pid = 123

        def __init__(self, *_args, **_kwargs):
            (tmp_path / "asgi-ready").write_text(str(time.monotonic()), encoding="ascii")

        def poll(self):
            return None

        def terminate(self):
            pass

        def wait(self, _timeout):
            pass

    async def unexpected_http(*_args, **_kwargs):
        raise AssertionError("cold startup sent an HTTP request before replay")

    monkeypatch.setattr(terminal_poll.subprocess, "Popen", FakeProcess)
    monkeypatch.setattr(terminal_poll.httpx.AsyncClient, "get", unexpected_http)
    monkeypatch.setattr(terminal_poll.psutil, "Process", lambda pid: pid)
    data = tmp_path / "data"
    data.mkdir()
    (data / "operator.token").write_text("fake-scratch-token", encoding="ascii")

    async def run():
        startup = {}
        async with terminal_poll.server(tmp_path, data, startup=startup, profile_clock=True) as (api, _, process):
            assert process == 123
            assert api.cookies
            assert startup["app_ready_from_launch_ms"] >= 0
            assert "ready_monotonic" in startup and "cold_health_ms" not in startup

    asyncio.run(run())


def test_not_modified_requires_prior_validated_payload(tmp_path, monkeypatch):
    async def run():
        count = 0

        async def request(_method, _path, **kwargs):
            nonlocal count
            count += 1
            req = httpx.Request("GET", "http://127.0.0.1")
            if count == 1:
                assert not kwargs.get("headers")
                return httpx.Response(304, request=req)
            if count == 2:
                assert not kwargs.get("headers")
                return httpx.Response(200, json={"ok": True}, headers={"ETag": '"fixture"'}, request=req)
            assert kwargs["headers"] == {"If-None-Match": '"fixture"'}
            return httpx.Response(304, request=req)

        events = [replay.Event(index * 0.005, 0, "health", number=index) for index in range(3)]
        monkeypatch.setattr(replay, "mini_plan", lambda: (0.025, events))
        async def unexpected_output(_size, *, marker, sequence):
            raise AssertionError((marker, sequence))

        targets = replay.Targets(project="profile-00", pane="fake-pane", agent="fake-agent", recipient="fake-recipient",
                                 task="fake-task", transcript=tmp_path / "chat.md", expected_links={},
                                 terminal_output=unexpected_output, session_id="fake-session", initial_turns=4)
        async with httpx.AsyncClient(base_url="http://127.0.0.1") as api:
            result = await replay.replay(api, "ordinary", targets=targets, mini=True, request=request)
        assert result["counts"]["health"]["completed"] == 2
        assert result["status"]["health"] == {200: 1, 304: 1}
        assert result["violations"] and "304 without" in result["violations"][0]

    asyncio.run(run())


def test_first_offered_request_keeps_its_result_when_overtaken():
    async def run():
        second_finished = asyncio.Event()

        async def dispatch(event):
            if event.number == 0:
                await second_finished.wait()
                await asyncio.sleep(0.005)
            else:
                second_finished.set()
            return replay.Observation(status=200)

        events = [replay.Event(0, 0, "tabs", number=0), replay.Event(0.005, 0, "tabs", number=1)]
        result = await replay.execute(events, duration=0.025, dispatch=dispatch)
        offered, completed = result["first"]["tabs"], result["first_valid_completion"]["tabs"]
        assert offered["offered_offset_s"] == 0
        assert completed["offered_offset_s"] == 0.005
        assert offered["since_ready_ms"] > completed["since_ready_ms"]

    asyncio.run(run())


def test_first_offered_request_miss_or_failure_cannot_be_replaced():
    async def run():
        async def dispatch(event):
            if event.operation == "busy":
                await asyncio.sleep(0.015)
            if event.operation == "fails" and event.number == 0:
                raise replay.WrongPayload("failed first request")
            return replay.Observation(status=200)

        events = [
            replay.Event(0, 0, "busy"), replay.Event(0.005, 0, "misses"),
            replay.Event(0.035, 0, "misses", number=1),
            replay.Event(0.045, 0, "fails"), replay.Event(0.055, 0, "fails", number=1),
        ]
        result = await replay.execute(events, duration=0.075, dispatch=dispatch, max_in_flight=1)
        assert "misses" not in result["first"] and "fails" not in result["first"]
        assert result["first_outcomes"]["misses"]["outcome"] == "missed"
        assert result["first_outcomes"]["fails"]["outcome"] == "failed"
        assert result["first_valid_completion"]["misses"]["offered_offset_s"] == 0.035
        assert result["first_valid_completion"]["fails"]["offered_offset_s"] == 0.055

    asyncio.run(run())
