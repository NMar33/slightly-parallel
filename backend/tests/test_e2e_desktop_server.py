"""Exercise the benchmark server's Uvicorn entry point in each launch mode."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


def _check_read_profile():
    from backend.routers import terminal
    from tests import e2e_desktop_server as fixture

    now = 0
    fixture.time = SimpleNamespace(perf_counter_ns=lambda: now)
    chunks = [b"a" * 128, b"b" * 129]
    sent = []

    class Session:
        session_id = "sample"
        closed = False

        def __init__(self, subscriber):
            self.buffer = bytearray()
            self.subscribers = [subscriber]
            self.output = iter(zip([*chunks, b""], [11, 19, 100]))

        def read_chunk(self):
            nonlocal now
            data, elapsed = next(self.output)
            now += elapsed
            return data

    async def streamed_app(scope, receive, send):
        class Subscriber:
            async def send_bytes(self, data):
                await send({"type": "websocket.send", "bytes": data})

            async def close(self, code, reason):
                await send({"type": "websocket.close", "code": code, "reason": reason})

        await terminal._pump(Session(Subscriber()))

    async def send(message):
        nonlocal now
        now += 3
        if message["type"] == "websocket.send":
            sent.append(message["bytes"])

    fixture.backend_app = streamed_app
    scope = {"type": "websocket", "path": "/ws/terminal/sample", "headers": [
        (b"sec-websocket-extensions", b"permessage-deflate"),
    ]}
    asyncio.run(fixture.app(scope, None, send))

    assert sent == chunks
    assert fixture.read_stats == {}
    assert json.loads(Path(fixture.profile_path).read_text(encoding="utf-8")) == {
        "session": "sample",
        "read": {"bytes": 257, "total_ns": 30, "max_ns": 19, "sizes": {"128": 1, "1024": 1}},
        "send": {"bytes": 257, "total_ns": 6, "max_ns": 3, "sizes": {"128": 1, "1024": 1}},
        "extensions_offered": ["permessage-deflate"],
    }


@pytest.mark.parametrize("mode", ["unprofiled", "1", "get-content"])
def test_benchmark_server_starts_in_every_mode(tmp_path, mode):
    env = {
        **os.environ,
        "SP_DATA_ROOT": str(tmp_path / "data"),
        "SP_BACKUP_ROOT": str(tmp_path / "backups"),
        "SP_SANDBOX": "1",
        "SP_ENABLE_TERMINAL": "1",
        "SP_LOG_FILE": "0",
        "SP_EXAMPLE": "0",
    }
    if mode == "unprofiled":
        env.pop("SP_BENCH_OUTPUT_PROFILE", None)
        env.pop("SP_BENCH_OUTPUT_PROFILE_PATH", None)
    else:
        env["SP_BENCH_OUTPUT_PROFILE"] = mode
        env["SP_BENCH_OUTPUT_PROFILE_PATH"] = str(tmp_path / "output-profile.ndjson")
    result = subprocess.run(
        [sys.executable, "-c", """
import os

from fastapi.testclient import TestClient
from uvicorn.importer import import_from_string

from backend import server
from tests.test_e2e_desktop_server import _check_read_profile

# The benchmark needs the real routes and lifespan. The suite already
# covers the production file watchers, which outlive this short smoke test.
server._app = server.create_app(watch=False, run_monitor=False, autoinstall_skills=False)
with TestClient(import_from_string("tests.e2e_desktop_server:app"), base_url="http://127.0.0.1:8123") as client:
    response = client.get("/api/health")
    assert response.status_code == 200, response.text
if "SP_BENCH_OUTPUT_PROFILE_PATH" in os.environ:
    _check_read_profile()
"""],
        cwd=Path(__file__).resolve().parents[1], env=env,
        capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr
