"""The report to send when something is wrong (backend/diagnostics.py,
GET /api/diagnostics/report, sp.py report) and the memory line it reads."""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path

from fastapi.testclient import TestClient

from backend import diagnostics, logbook


def _log(path: Path, *recs: dict) -> None:
    path.write_text("".join(json.dumps(r) + "\n" for r in recs), encoding="utf-8")


def test_the_report_from_the_files_alone_says_what_happened_and_holds_no_chat_text(data_root: Path, tmp_path: Path) -> None:
    now = time.time()
    chat = next(data_root.glob("projects/*/chats/*/chat.md"))
    chat.write_text(chat.read_text(encoding="utf-8") + "\nthe secret plan: zebra-quartz-17\n", encoding="utf-8")
    (data_root / ".capture").mkdir(exist_ok=True)
    (data_root / ".capture" / "errors.jsonl").write_text(json.dumps(
        {"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "project": "alpha", "agent_id": "cc-x", "tool": "claude-code",
         "error": "turn times not kept: OSError", "text": "the lost prompt: zebra-quartz-17"}) + "\n", encoding="utf-8")
    log = tmp_path / "sp.log"
    _log(log,
         {"ts": now - 600, "level": "INFO", "logger": "sp.memory", "msg": "memory 210 MB, peak 230 MB"},
         {"ts": now - 500, "level": "WARNING", "logger": "sp.server", "msg": "req", "method": "GET",
          "path": "/api/snapshot", "status": 200, "ms": 900, "why": "slow"},
         {"ts": now - 400, "level": "ERROR", "logger": "sp.server", "msg": "unhandled error 1: GET /api/x",
          "exc": "Traceback\n  File x\n    y()\n    ^^^\nValueError: bad row"})
    text = diagnostics.report(app_root=tmp_path, data_root=data_root, log_file=log,
                              supervisor_file=tmp_path / "server.log", now=now)
    assert "## Machine" in text and "not reached" in text
    assert "memory 210 MB, peak 230 MB" in text and "GET /api/snapshot" in text
    assert "ValueError: bad row" in text                       # the message, not the caret line
    assert "turn times not kept" in text and "claude-code · alpha (1)" in text
    assert "zebra-quartz-17" not in text                       # no chat text
    assert str(Path.home()) not in text or str(Path.home()) == "/"


def test_a_logs_lines_end_where_they_were_written_to_end(tmp_path: Path) -> None:
    log = tmp_path / "server.log"
    log.write_bytes("one\r\ntwo\u2028still two\r\n".encode())
    assert diagnostics._tail(log, 10) == ["one", "two\u2028still two"]


def test_the_endpoint_sends_it_as_a_file(client: TestClient, data_root: Path) -> None:
    (data_root / ".capture").mkdir(exist_ok=True)
    (data_root / ".capture" / "errors.jsonl").write_text(json.dumps(
        {"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "project": "alpha", "agent_id": "cc-x", "tool": "claude-code",
         "error": "Stop: TimeoutError", "text": "the lost answer:\u2028zebra-quartz-17"}, ensure_ascii=False) + "\n", encoding="utf-8")
    r = client.get("/api/diagnostics/report")
    assert r.status_code == 200
    assert r.headers["content-disposition"].startswith('attachment; filename="slightly-parallel-report-')
    assert "Stop: TimeoutError" in r.text and "zebra-quartz-17" not in r.text, "a lost turn's text stays on the machine"
    assert "## Server now" in r.text and "peak" in r.text and "## The running server's summary" in r.text


def test_the_memory_line_warns_on_a_jump(monkeypatch, caplog) -> None:
    readings = iter([{"rss_mb": 200.0, "peak_mb": 200.0, "threads": 9, "open_files": 4},
                     {"rss_mb": 600.0, "peak_mb": 600.0, "threads": 9, "open_files": 4}])
    monkeypatch.setattr(logbook, "process_memory", lambda: next(readings))
    monkeypatch.setattr(logbook, "_last_rss", 0.0)
    with caplog.at_level(logging.INFO, logger="sp.memory"):
        logbook.note_memory()
        logbook.note_memory()
    first, second = [r for r in caplog.records if r.name == "sp.memory"]
    assert first.levelno == logging.INFO and second.levelno == logging.WARNING
    assert "+400 MB" in second.getMessage()


def test_a_test_server_keeps_its_own_log(monkeypatch) -> None:
    monkeypatch.delenv("SP_LOG_DIR", raising=False)
    monkeypatch.setenv("SP_SANDBOX", "1")
    assert logbook.log_dir().parts[-2:] == (".sp", "sandbox")
    monkeypatch.delenv("SP_SANDBOX")
    assert logbook.log_dir().name in (".sp", ".merkhet")


def test_process_memory_reads_something_here() -> None:
    m = logbook.process_memory()
    assert m["rss_mb"] > 0 and m["peak_mb"] >= m["rss_mb"] and m["threads"] >= 1


def test_minute_resources_warn_for_sustained_growth(monkeypatch, caplog):
    from collections import deque
    from backend import ultralog

    events = []
    monkeypatch.setattr(ultralog, "emit", lambda kind, **fields: events.append((kind, fields)))
    history = deque(maxlen=3)
    base = logbook.resource_sample(4)
    assert sum(base["python_threads"].values()) >= 1
    for n in [20, 21, 19, 24, 30]:
        logbook.record_resources(history, {**base, "threads": n})
    assert [event["growing"] for _, event in events] == [[], [], [], [], ["threads"]]
    assert events[-1][0] == "resources" and events[-1][1]["source"] == "server_minute"
    assert any(r.name == "sp.resources" and r.levelno == logging.WARNING for r in caplog.records)


def test_thread_stacks_require_the_local_operator(data_root):
    from backend.server import create_app, operator_cookie

    app = create_app(data_root, watch=False, run_monitor=False)
    route = "/api/monitor/thread-stacks"
    for host, permitted in [("127.0.0.1", True), ("192.0.2.3", False)]:
        with TestClient(app, client=(host, 4321)) as c:
            c.cookies.clear()
            assert c.get(route).status_code == 403
            c.cookies.set(*operator_cookie(app))
            assert c.get(route, headers={"x-sp-via": "mcp"}).status_code == 403
            assert c.get(route, headers={"Origin": "https://example.org"}).status_code == 403
            response = c.get(route)
            assert response.status_code == (200 if permitted else 403)
            if permitted:
                assert response.headers["cache-control"] == "no-store"
                frames = [f for t in response.json()["threads"] for f in t["stack"]]
                assert frames and all(set(f) == {"file", "line", "function"} for f in frames)


def test_sample_published_to_monitor_and_archived_with_live_thread_counts(client, tmp_path):
    import asyncio
    import threading
    from backend import ultralog
    from backend.server import _memory_loop

    state = client.app.state
    root = tmp_path / "ultralog"

    async def sample():
        task = asyncio.create_task(_memory_loop(client.app))
        try:
            async with asyncio.timeout(5):
                while getattr(state, "server_resources", None) is None:
                    await asyncio.sleep(0.01)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    with ultralog.Recorder(root) as recorder, ultralog.configured(recorder):
        assert any(t.name == "sp-ultralog" for t in threading.enumerate())
        client.portal.call(sample)
        response = client.get("/api/monitor/now")
        assert response.is_success
        current = response.json()["server_resources"]
    events = [event for event in ultralog.read(root) if event["kind"] == "resources" and event.get("source") == "server_minute"]
    assert len(events) == 1
    assert events[0]["source"] == "server_minute"
    assert {key: events[0][key] for key in current} == current
    assert current["threads"] >= 1 and current["asyncio_tasks"] >= 1
    assert current["python_threads"].get("ultra") == 1, current["python_threads"]
