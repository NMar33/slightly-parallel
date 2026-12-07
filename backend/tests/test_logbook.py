"""The log is small, sums itself up, and comes out as text an AI can read."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import logbook
from backend.server import create_app


def test_the_ring_keeps_only_the_last_lines():
    ring = logbook.RingHandler(size=5)
    lg = logging.getLogger("test.ring")
    lg.addHandler(ring)
    try:
        for i in range(9):
            lg.info("line %d", i)
    finally:
        lg.removeHandler(ring)
    assert [r["msg"] for r in ring.snapshot()] == [f"line {i}" for i in range(4, 9)]
    assert ring.tail(2) == ring.snapshot()[-2:]


def test_the_stats_sum_requests_by_path_shape_and_name_the_slow_ones():
    rows = [
        {"ts": 1.0, "level": "INFO", "logger": "s", "msg": "req", "method": "GET",
         "path": "/api/tasks/tk_1234abcd", "status": 200, "ms": 20},
        {"ts": 2.0, "level": "WARNING", "logger": "s", "msg": "req", "method": "GET",
         "path": "/api/tasks/tk_99aabbcc", "status": 200, "ms": 900, "why": "slow"},
        {"ts": 3.0, "level": "INFO", "logger": "s", "msg": "req", "method": "GET",
         "path": "/api/health", "status": 500, "ms": 1},
        {"ts": 4.0, "level": "INFO", "logger": "db", "msg": "views rebuilt: projects=1", "ms": 120},
        {"ts": 5.0, "level": "ERROR", "logger": "s", "msg": "request failed", "exc": "X: y"},
    ]
    s = logbook.stats(rows)
    assert s["requests"]["n"] == 3 and s["requests"]["slow_n"] == 1
    by = {p["path"]: p for p in s["requests"]["by_path"]}
    assert by["GET /api/tasks/{id}"]["n"] == 2 and by["GET /api/tasks/{id}"]["max_ms"] == 900
    assert by["GET /api/health"]["errors"] == 1
    assert s["rebuilds"] == {"n": 1, "p50_ms": 120, "max_ms": 120, "last_ms": 120}
    assert s["errors_n"] == 1 and s["warnings_n"] == 1
    assert s["requests"]["by_path"][0]["path"] == "GET /api/tasks/{id}", "the costliest first"


def test_the_health_page_reads_the_log_and_copies_it_as_text(tmp_path: Path):
    root = tmp_path / "data"
    root.mkdir()
    app = create_app(data_root=root, watch=False)
    with TestClient(app) as c:
        assert c.get("/api/health").status_code == 200
        d = c.get("/api/logs?limit=50").json()
        s = d["summary"]
        assert s["data_root"] == str(root)
        assert s["uptime_s"] >= 0 and "rebuilds" in s and "requests" in s
        assert any(r["msg"] == "req" and r["path"] == "/api/health" for r in d["records"])
        t = c.get("/api/logs/text?limit=50")
        assert t.status_code == 200 and t.headers["content-type"].startswith("text/plain")
        assert "# Slightly Parallel health" in t.text and "GET /api/health → 200" in t.text
        assert "## Log tail" in t.text


def test_a_slow_request_is_named_slow_in_the_log(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(logbook, "SLOW_REQUEST_MS", 0)
    root = tmp_path / "data"
    root.mkdir()
    app = create_app(data_root=root, watch=False)
    with TestClient(app) as c:
        c.get("/api/health")
        rows = [r for r in logbook.RING.snapshot() if r.get("path") == "/api/health"]
    assert rows and rows[-1]["level"] == "WARNING" and rows[-1]["why"] == "slow"


@pytest.mark.parametrize("app_ref", ["backend.server:app", "tests.e2e_desktop_server:app"])
def test_uvicorn_and_playwright_server_output_mask_terminal_tokens(tmp_path: Path, app_ref: str):
    result = subprocess.run(
        [sys.executable, "-c", """
import asyncio
import logging
import os
import socket

import httpx
import uvicorn
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

async def exercise():
    # Apply Uvicorn's defaults just as the Playwright webServer command does.
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        config = uvicorn.Config(os.environ["SP_TEST_APP"], host="127.0.0.1", port=port)
        server = uvicorn.Server(config)
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            while not server.started:
                if serving.done():
                    await serving
                    raise RuntimeError("server stopped before startup")
                await asyncio.sleep(0.01)
            for key in ("token", "%74oke%6E"):
                path = f"/ws/terminal/example?{key}=sample-ws-token&cols=82"
                async with connect(f"ws://127.0.0.1:{port}{path}", proxy=None) as client:
                    try:
                        await client.recv()
                    except ConnectionClosed as exc:
                        assert exc.rcvd is not None
                        assert exc.rcvd.code in (4401, 4403)
                    else:
                        raise AssertionError("terminal accepted a sample token")
            # Access logging is normally quiet, but must still be safe when enabled.
            logging.getLogger("uvicorn.access").setLevel(logging.INFO)
            async with httpx.AsyncClient(trust_env=False) as http:
                response = await http.get(f"http://127.0.0.1:{port}/api/health?sp%5Fto%4Ben=sample-access-token&limit=5")
                assert response.status_code == 200
        finally:
            server.should_exit = True
            await serving

async def main():
    await asyncio.wait_for(exercise(), timeout=15)

asyncio.run(main())
"""],
        cwd=Path(__file__).resolve().parents[1],
        env={**os.environ, "SP_TEST_APP": app_ref, "SP_DATA_ROOT": str(tmp_path / "data"),
             "SP_BACKUP_ROOT": str(tmp_path / "backups"), "SP_EXAMPLE": "0", "SP_SANDBOX": "1",
             "SP_ENABLE_TERMINAL": "1", "SP_LOG_DIR": str(tmp_path / "logs"), "SP_LOG_FILE": "1",
             "PYTHONIOENCODING": "utf-8"},
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace", timeout=25,
    )
    # Playwright pipes these same streams. Never include their raw contents in failure output.
    if any(token in result.stdout for token in ("sample-ws-token", "sample-access-token")):
        pytest.fail("Uvicorn output exposed a query token", pytrace=False)
    assert result.returncode == 0, logbook.redact(result.stdout)
    assert '"WebSocket /ws/terminal/example?token=…&cols=82" [accepted]' in result.stdout
    assert '"WebSocket /ws/terminal/example?%74oke%6E=…&cols=82" [accepted]' in result.stdout
    assert "GET /api/health?sp%5Fto%4Ben=…&limit=5 HTTP/" in result.stdout


@pytest.mark.parametrize("key", ["token", "%74oke%6e", "sp%5Fto%4Ben"])
def test_logbook_masks_tokens_in_structured_fields_and_exceptions(key: str):
    token = "sample-structured-token"
    ring = logbook.RingHandler()
    try:
        raise ValueError(f"/ws/terminal/example?{key}={token}")
    except ValueError:
        record = logging.LogRecord("test", logging.ERROR, "", 1, "req", (), sys.exc_info())
    record.path = f"/ws/terminal/example?{key}={token}&cols=82"
    ring.emit(record)
    for output in (logbook.line(ring.snapshot()[0]), logbook.JsonFormatter().format(record)):
        if token in output:
            pytest.fail("structured log exposed a query token", pytrace=False)
        assert f"/ws/terminal/example?{key}=…&cols=82" in output
        assert f"ValueError: /ws/terminal/example?{key}=…" in output


def test_a_rebuild_line_says_whether_it_walked_every_file() -> None:
    """The «views rebuilt» line names its walk (full or partial) in the log
    file and the ring, so partial builds can be counted in .sp/sp.log."""
    record = logging.LogRecord("sp.db", logging.INFO, __file__, 1, "views rebuilt: projects=%d", (3,), None)
    record.ms, record.walk = 41, "partial"
    line = json.loads(logbook.JsonFormatter().format(record))
    assert line["walk"] == "partial" and line["ms"] == 41
    ring = logbook.RingHandler()
    ring.emit(record)
    assert ring.tail(10)[-1]["walk"] == "partial"
