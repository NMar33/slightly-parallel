"""Compare captured turns and retry one accepted write across a server restart."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from hashlib import sha256
from http.client import HTTPException
from pathlib import Path
from typing import Any

from hardware import (
    CPU_P95_MS,
    CPU_P99_MS,
    FSYNC_MAX,
    PROBES,
    PROJECT,
    SAMPLES,
    Endpoint,
    Limits,
    capture,
    percentiles,
    server,
)
from loopback import Loopback


def pages(endpoint: Endpoint, expected_agents: set[str]) -> dict:
    results = {}
    for path in ("/api/health", "/api/snapshot", "/api/sessions"):
        samples = []
        for _ in range(PROBES):
            began = time.perf_counter()
            status, body = endpoint.request(path)
            samples.append((time.perf_counter() - began) * 1000)
            assert status == 200 and isinstance(body, dict), f"{path} did not return a usable page"
            if path == "/api/snapshot":
                seen = {row["agent_id"] for row in body["agents"] if row["project"] == PROJECT}
                assert seen == expected_agents, "the first snapshot omitted captured chats"
            elif path == "/api/sessions":
                assert body["sessions"], "the sessions page omitted all captured turns"
        results[path] = percentiles(samples)
    return results


def one_message(endpoint: Endpoint, proxy: Loopback | None, agents: list[str]) -> dict:
    marker = {
        "agent_id": agents[0], "to": agents[1], "text": "slow hardware fixture message",
        "request_id": "slow-hardware-message", "defer": True,
    }
    if proxy is not None:
        proxy.lose_reply.set()
        try:
            endpoint.request("/api/messages", body=marker)
        except (HTTPException, ConnectionResetError):
            assert proxy.lost_id and not proxy.lose_reply.is_set(), "the link did not cut an accepted reply"
        else:
            raise AssertionError("expected the local link to cut the response")
    status, sent = endpoint.request("/api/messages", body=marker)
    assert status in (200, 201), sent
    ident = sent["message"]["id"]
    if proxy is not None:
        assert ident == proxy.lost_id, "the retry changed the accepted message"
    return {"id": ident, "body": marker}


def check_message(endpoint: Endpoint, message: dict) -> None:
    status, sent = endpoint.request("/api/messages", body=message["body"])
    assert status == 200 and sent["message"]["id"] == message["id"], "restart lost the request identity"
    status, detail = endpoint.request(f"/api/messages/{message['id']}")
    assert status == 200 and detail["message"]["text"] == message["body"]["text"], "restart lost the message body"
    status, listing = endpoint.request("/api/messages")
    assert status == 200
    assert sum(row.get("text") == message["body"]["text"] for row in listing["messages"]) == 1


def run_case(work: Path, kind: str, *, samples: int = SAMPLES,
             record_property: Callable[[str, str], None] | None = None) -> dict:
    started_at = time.monotonic()
    metrics: dict[str, Any] = {"profile": kind, "hook_transport": "offline", "ok": False}
    report = os.environ.get("SLOW_HARDWARE_JUNIT")
    try:
        limits = Limits(work, kind)
        metrics["limit"] = limits.calibrate()
        if kind == "disk":
            metrics["disk_observation"] = f"На этом диске одиночный fsync = {metrics['limit']['single_fsync_ms']} мс"
        metrics["hook"], folders = capture(limits, samples)
        digests = {path / "chat.md": sha256((path / "chat.md").read_bytes()).digest() for path in folders}
        agents = sorted(path.name for path in folders)
        proxy_factory = Loopback if kind == "network" else None
        metrics["starts_ms"] = []
        with server(limits, 1, proxy_factory) as (endpoint, started, proxy):
            metrics["starts_ms"].append(round(started, 2))
            metrics["pages_ms"] = pages(endpoint, set(agents))
            if proxy is not None:
                assert metrics["pages_ms"]["/api/health"]["p50"] >= 150, "the modeled link did not delay HTTP"
            message = one_message(endpoint, proxy, agents)
        with server(limits, 2, proxy_factory) as (endpoint, started, _proxy):
            metrics["starts_ms"].append(round(started, 2))
            metrics["restart_pages_ms"] = pages(endpoint, set(agents))
            check_message(endpoint, message)
        assert all(sha256(path.read_bytes()).digest() == expected for path, expected in digests.items()), (
            "capture bytes changed or were lost across the restart"
        )
        metrics["persisted"] = {"chats": len(folders), "messages": 1}
        violations = {}
        for event, max_syncs in FSYNC_MAX.items():
            observed = metrics["hook"][event]
            cpu = observed["cpu_ms"]
            syncs = observed["fsync_calls"]["max"]
            if cpu["p95"] > CPU_P95_MS or cpu["p99"] > CPU_P99_MS or syncs > max_syncs:
                violations[event] = {"cpu_ms": cpu, "most_fsync_calls": syncs}
        metrics["hook_work_budget"] = {"cpu_p95_ms": CPU_P95_MS, "cpu_p99_ms": CPU_P99_MS,
                                       "max_fsync_calls": FSYNC_MAX}
        metrics["hook_work_budget_violations"] = violations
        assert not violations, f"{kind}: {violations}"
        metrics["ok"] = True
        return metrics
    finally:
        metrics["elapsed_s"] = round(time.monotonic() - started_at, 2)
        if record_property is not None:
            record_property("slow_hardware", json.dumps(metrics, ensure_ascii=False, separators=(",", ":")))
            if "disk_observation" in metrics:
                record_property("disk_observation", metrics["disk_observation"])
        if report:
            output = Path(report).with_name(f"slow-hardware-{kind}.json")
            output.write_text(json.dumps(metrics, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
