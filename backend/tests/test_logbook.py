"""The log is small, sums itself up, and comes out as text an AI can read."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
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


@pytest.mark.parametrize("via_env", [False, True])
def test_logs_route_reports_the_live_handlers_actual_path_and_source(
    tmp_path: Path, monkeypatch, via_env: bool,
):
    """GET /api/logs reports the real live ArchivingFileHandler's path and folder (never reconstructed
    by hand from env or data_root), and writes real records to that exact path."""
    root_logger = logging.getLogger()
    before_handlers = list(root_logger.handlers)
    before_file = logbook.LOG_FILE
    before_fh = logbook._FILE_HANDLER
    before_source = logbook.LOG_ROOT_SOURCE
    data_root = tmp_path / "data"
    real_log_dir = tmp_path / ("env_logs" if via_env else "program_sp")
    data_root.mkdir()

    if via_env:
        monkeypatch.setenv("SP_LOG_DIR", str(real_log_dir))
    else:
        monkeypatch.delenv("SP_LOG_DIR", raising=False)
        monkeypatch.setattr(logbook, "log_dir", lambda: real_log_dir)

    for h in list(root_logger.handlers):
        root_logger.removeHandler(h)
    logbook._FILE_HANDLER = None
    logbook.LOG_FILE = None
    logbook.LOG_ROOT_SOURCE = ""
    try:
        logbook.install(file=True)
        fh = logbook._FILE_HANDLER
        assert fh is not None
        # Even if env or LOG_FILE drifts after startup, the route still reports the live handler's path.
        monkeypatch.setenv("SP_LOG_DIR", str(tmp_path / "other_unrelated_dir"))
        monkeypatch.setattr(logbook, "LOG_FILE", tmp_path / "stale" / "sp.log")
        app = create_app(data_root=data_root, watch=False)
        with TestClient(app) as c:
            marker = f"live-handler-probe-{via_env}"
            logging.getLogger("sp.probe").info(marker)
            d = c.get("/api/logs?limit=50").json()
        s = d["summary"]
        assert s["log_file"] == str(fh.path)
        assert s["log_root"] == str(fh.path.parent)
        assert s["log_root"] == str(real_log_dir)
        assert s["log_root_source"] == ("SP_LOG_DIR" if via_env else "program")
        assert marker in Path(s["log_file"]).read_text(encoding="utf-8")
    finally:
        for h in list(root_logger.handlers):
            root_logger.removeHandler(h)
            if h not in before_handlers:
                h.close()
        for h in before_handlers:
            root_logger.addHandler(h)
        logbook.LOG_FILE = before_file
        logbook._FILE_HANDLER = before_fh
        logbook.LOG_ROOT_SOURCE = before_source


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


# ---------------------------------------------------------------------------
# The file: no line is lost when it is cut, compressed and kept
# ---------------------------------------------------------------------------
#
# Several processes write one log with a cut size of a few kilobytes. A
# line is "<who> <n> <payload>", the payload one letter repeated: a line that
# is torn, mixed with another or written twice shows as such.

_WRITER = r'''
import json, logging, os, sys, threading, time
from pathlib import Path
from backend import logbook

cfg = json.loads(sys.argv[1])
logbook.ARCHIVE_TICK_S = cfg.get("tick", 0.02)
fsync_delay_s = cfg.get("fsync_delay_s", 0)
if fsync_delay_s > 0:
    real_fsync = os.fsync

    def slow_fsync(fd):
        time.sleep(fsync_delay_s)
        return real_fsync(fd)

    os.fsync = slow_fsync

hits = {"n": 0}
cuts = {"n": 0}


def stage(name):
    if name != cfg.get("at"):
        return
    hits["n"] += 1
    if hits["n"] != cfg.get("hit", 1):
        return
    if cfg["then"] == "die":            # as a kill: no handler, no flush, the system closes the files
        os._exit(77)
    Path(cfg["path"] + "." + cfg["who"] + ".stopped").write_text("x")
    time.sleep(3600)                    # as a stopped process: it holds what it held and does nothing


def staged(name):
    if name == "cut":                   # this writer renamed the full file into an archive
        cuts["n"] += 1
    if cfg.get("at"):
        stage(name)


logbook._stage = staged
handler = logbook.ArchivingFileHandler(Path(cfg["path"]), max_bytes=cfg.get("max_bytes", 4096))
handler.setFormatter(logging.Formatter("%(message)s"))
if cfg.get("keeper", True):
    handler.start_keeper()
log = logging.getLogger("writer")
log.addHandler(handler)
log.setLevel(logging.INFO)
log.propagate = False


def run(who):
    sizes = cfg.get("sizes", [0, 7, 64, 200])
    for n in range(cfg["count"]):
        log.info("%s %d %s", who, n, cfg["letter"] * sizes[n % len(sizes)])
        if cfg.get("maintain") and n % 25 == 0:
            logbook.keep_archives(Path(cfg["path"]))


threads = [threading.Thread(target=run, args=(cfg["who"] + "." + str(t),)) for t in range(cfg.get("threads", 1))]
for t in threads:
    t.start()
for t in threads:
    t.join()
print("done", flush=True)
time.sleep(cfg.get("linger", 0.05))
handler.close()
print("cuts", cuts["n"], flush=True)
'''


def _writer(path: Path, who: str, count: int, **more) -> subprocess.Popen:
    cfg = {"path": str(path), "who": who, "letter": who[0], "count": count, **more}
    return subprocess.Popen([sys.executable, "-c", _WRITER, json.dumps(cfg)], cwd=Path(__file__).resolve().parents[1],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def _end(writer: subprocess.Popen, timeout: float = 120) -> tuple[int, str]:
    """A writer's exit code and what it said on stderr; its pipes are closed."""
    _, said = writer.communicate(timeout=timeout)
    return writer.returncode, said


def _end_counting_cuts(writer: subprocess.Popen, timeout: float = 120) -> tuple[int, str, int]:
    """As _end, and how many times this writer cut the full file (what it says last)."""
    said_out, said = writer.communicate(timeout=timeout)
    cuts = [int(line.split()[1]) for line in said_out.splitlines() if line.startswith("cuts ")]
    return writer.returncode, said, cuts[-1] if cuts else -1


def _settle(path: Path) -> dict[str, int]:
    """Maintenance passes until nothing is left to compress."""
    done = {}
    for _ in range(200):
        done = logbook.keep_archives(path)
        if not done["busy"] and not done["waiting"]:
            break
    return done


def _lines_of(path: Path, sizes: list[int] | None = None) -> dict[str, list[int]]:
    """Every line of the log, checked whole, as who -> the numbers in the order found."""
    from backend.hookshared import server_log_lines

    sizes = sizes or [0, 7, 64, 200]
    found: dict[str, list[int]] = {}
    for file in logbook.log_files(path):
        for line in server_log_lines(file):
            who, number, payload = (line.split(" ", 2) + [""])[:3]
            assert payload == who[0] * sizes[int(number) % len(sizes)], (file.name, line[:120], len(line))
            found.setdefault(who, []).append(int(number))
    return found


def _nothing_left_behind(path: Path) -> None:
    names = sorted(entry.name for entry in path.parent.iterdir())
    assert not [name for name in names if name.endswith(".tmp")], names
    plain = {name for name in names if name.startswith("sp-") and name.endswith(".log")}
    assert not plain, plain                                   # every cut file is compressed by now
    assert not [name for name in names if name.endswith(".log.gz") and name.removesuffix(".gz") in plain]


@pytest.mark.parametrize("processes", [2, 3, 4])
def test_every_line_of_several_processes_is_in_the_log_once(tmp_path: Path, processes: int):
    path = tmp_path / "sp.log"
    writers = [_writer(path, "abcd"[k], 1500) for k in range(processes)]
    ended = [_end_counting_cuts(w, 120) for w in writers]
    assert [code for code, _, _ in ended] == [0] * processes, ended
    # One more writer, alone and with no maintenance thread of its own: nobody is at maintenance,
    # so every full file it meets is cut — the cuts of this test do not wait on a fast machine.
    alone = _end_counting_cuts(_writer(path, "z", 200, keeper=False), 120)
    assert alone[0] == 0 and alone[2] >= 2, alone
    ended.append(alone)
    _settle(path)
    found = _lines_of(path)
    wrote = {f"{'abcd'[k]}.0": list(range(1500)) for k in range(processes)} | {"z.0": list(range(200))}
    assert {who: sorted(numbers) for who, numbers in found.items()} == wrote
    assert all(numbers == sorted(numbers) for numbers in found.values())      # one writer's lines keep their order
    # How often the writers that run together cut the file is a matter of speed: a writer skips
    # the cut while another is at maintenance, and on a slow machine that is nearly always. What
    # does not depend on speed: every cut a writer made is an archive that is still there.
    cuts = [made for _, _, made in ended]
    assert min(cuts) >= 0, cuts
    assert len(logbook.log_files(path)) == sum(cuts) + 1, (cuts, [file.name for file in logbook.log_files(path)])
    _nothing_left_behind(path)


def test_a_long_record_is_one_write_never_torn_or_mixed(tmp_path: Path):
    """A traceback of tens and hundreds of kilobytes from four processes at once."""
    path, sizes = tmp_path / "sp.log", [30_000, 150, 400_000, 0, 90_000, 64_001]
    writers = [_writer(path, "abcd"[k], 40, sizes=sizes, max_bytes=300_000) for k in range(4)]
    ended = [_end(w, 120) for w in writers]
    assert [code for code, _ in ended] == [0] * 4, ended
    _settle(path)
    found = _lines_of(path, sizes)
    assert {who: sorted(numbers) for who, numbers in found.items()} == {f"{letter}.0": list(range(40)) for letter in "abcd"}
    _nothing_left_behind(path)


def test_a_line_written_into_the_file_that_was_just_cut_stays(tmp_path: Path, monkeypatch):
    """The check "my file is still sp.log" and the write are two steps. Between
    them another process cuts the file: the line lands in the archive, and
    the archive is not compressed while this writer still holds it."""
    path = tmp_path / "sp.log"
    mine = logbook.ArchivingFileHandler(path, max_bytes=10**9)
    mine.setFormatter(logging.Formatter("%(message)s"))
    log = logging.getLogger("test.gap")
    log.addHandler(mine)
    log.setLevel(logging.INFO)
    log.propagate = False
    seen: list[dict[str, int]] = []

    def cut_now(name: str) -> None:
        if name == "checked" and not seen:
            archive = path.with_name("sp-20261214T000000.000000Z-1-1.log")
            os.replace(path, archive)                       # what another process's cut does
            seen.append(logbook.keep_archives(path))        # … and its maintenance pass, at once

    try:
        log.info("m 0 ")
        monkeypatch.setattr(logbook, "_stage", cut_now)
        log.info("m 1 ")                                     # checked, cut under it, written
        monkeypatch.setattr(logbook, "_stage", lambda name: None)
        assert seen == [{"compressed": 0, "waiting": 1, "pruned": 0, "busy": 0, "differ": 0}]
        assert [f.suffix for f in logbook.log_files(path)] == [".log"]       # the archive, plain; no live file yet
        log.info("m 2 ")                                     # sees the cut, lets go of the archive, opens a new file
        assert logbook.keep_archives(path)["compressed"] == 1
        assert _lines_of(path, [0]) == {"m": [0, 1, 2]}
        archive, live = logbook.log_files(path)
        assert archive.suffix == ".gz" and live == path and live.read_text() == "m 2 \n"
    finally:
        log.removeHandler(mine)
        mine.close()


@pytest.mark.parametrize("at", ["checked", "cut", "compressed", "published", "removed"])
def test_a_process_killed_at_any_step_loses_no_line_that_was_written(tmp_path: Path, at: str):
    path = tmp_path / "sp.log"
    # It writes until it dies: however the three share the maintenance, it gets to the step a third time.
    doomed = _writer(path, "k", 10**9, at=at, then="die", hit=3, maintain=True)
    others = [_writer(path, letter, 1200, maintain=True) for letter in "ab"]
    assert _end(doomed)[0] == 77
    ended = [_end(w, 120) for w in others]
    assert [code for code, _ in ended] == [0, 0], ended
    _settle(path)
    found = _lines_of(path)
    assert sorted(found["a.0"]) == list(range(1200)) and sorted(found["b.0"]) == list(range(1200))
    # The killed one: every line it wrote before it died, each once, none missing in between.
    assert found["k.0"] == list(range(len(found["k.0"]))) and found["k.0"], found["k.0"][:5]
    _nothing_left_behind(path)


def test_processes_killed_at_random_moments_lose_no_written_line(tmp_path: Path):
    import random

    path, rng = tmp_path / "sp.log", random.Random(7)
    steady = _writer(path, "s", 4000, maintain=True)
    killed = 0
    for round_ in range(12):
        victim = _writer(path, "v", 100_000, round=round_, maintain=True)
        try:
            victim.wait(timeout=rng.uniform(0.25, 0.6))
        except subprocess.TimeoutExpired:
            victim.kill()                                   # SIGKILL; TerminateProcess on Windows
            killed += 1
        _end(victim, 30)
    assert _end(steady, 180)[0] == 0
    assert killed >= 6, killed
    _settle(path)
    found = _lines_of(path)
    assert sorted(found["s.0"]) == list(range(4000))
    numbers = found["v.0"]
    assert len(numbers) == len(set(zip(numbers, _runs(numbers), strict=True))), "a line of a killed writer is there twice"
    for run in _split_runs(numbers):
        assert run == list(range(len(run))), run[:5]       # each killed writer: 0, 1, 2 … up to where it died
    _nothing_left_behind(path)


def _split_runs(numbers: list[int]) -> list[list[int]]:
    """One writer after another used the same name: split where the count starts again."""
    runs: list[list[int]] = []
    for number in numbers:
        if number == 0 or not runs:
            runs.append([])
        runs[-1].append(number)
    return runs


def _runs(numbers: list[int]) -> list[int]:
    out, run = [], -1
    for number in numbers:
        run += number == 0 or run < 0
        out.append(run)
    return out


@contextmanager
def _stopped_writer(path: Path, at: str, *, fsync_delay_s: float = 0) -> Iterator[subprocess.Popen]:
    """Wait until the writer stops at the requested stage, then reap it on exit."""
    flag = path.with_name(f"{path.name}.z.stopped")
    # The writer performs maintenance itself so the stage holds its only worker thread.
    with _writer(path, "z", 10**9, at=at, then="stop", hit=2, maintain=True, keeper=False,
                 fsync_delay_s=fsync_delay_s) as stopped:
        try:
            for _ in range(600):
                if flag.exists() or stopped.poll() is not None:
                    break
                threading.Event().wait(0.05)
            if not flag.exists():
                try:
                    code, err = _end(stopped, 5)
                except subprocess.TimeoutExpired:
                    pytest.fail(f"the neighbour is still running without reaching {at}")
                pytest.fail(f"the neighbour exited with {code} before reaching {at}: {err}")
            yield stopped
        finally:
            if stopped.poll() is None:
                stopped.kill()
                _end(stopped, 30)


@pytest.mark.parametrize("at", ["checked", "cut", "compressed"])
def test_a_stopped_neighbour_holding_a_lock_does_not_stop_the_log(tmp_path: Path, at: str):
    """The other writers finish and their records are readable while the neighbour holds a lock."""
    path = tmp_path / "sp.log"
    with _stopped_writer(path, at) as stopped:
        assert stopped.poll() is None, f"the neighbour exited at {at}"
        others = [_writer(path, letter, 1500, maintain=True) for letter in "abc"]
        ended = [_end(w, 120) for w in others]
        assert [code for code, _ in ended] == [0, 0, 0], ended
        found = _lines_of(path)                                 # read while the neighbour is still stopped
        assert all(sorted(found[f"{letter}.0"]) == list(range(1500)) for letter in "abc")
        assert stopped.poll() is None, f"the neighbour exited while the others wrote at {at}"
    _settle(path)
    found = _lines_of(path)
    assert all(sorted(found[f"{letter}.0"]) == list(range(1500)) for letter in "abc")
    assert found["z.0"] == list(range(len(found["z.0"])))
    _nothing_left_behind(path)


@pytest.mark.parametrize("at", ["cut", "compressed"])
def test_a_neighbour_reaches_the_second_maintenance_step_with_slow_fsync(tmp_path: Path, at: str):
    with _stopped_writer(tmp_path / "sp.log", at, fsync_delay_s=0.35) as stopped:
        assert stopped.poll() is None, f"the neighbour exited at {at}"


def test_threads_and_processes_at_maintenance_together_lose_nothing(tmp_path: Path):
    """Three processes, eight threads each, every one writing and calling the
    maintenance pass: one lock, taken on a descriptor of its own each time."""
    path = tmp_path / "sp.log"
    writers = [_writer(path, letter, 300, threads=8, maintain=True) for letter in "abc"]
    ended = [_end(w, 180) for w in writers]
    assert [code for code, _ in ended] == [0, 0, 0], ended
    _settle(path)
    found = _lines_of(path)
    assert {who: sorted(numbers) for who, numbers in found.items()} == \
        {f"{letter}.{t}": list(range(300)) for letter in "abc" for t in range(8)}
    _nothing_left_behind(path)


def test_a_file_cut_compressed_and_removed_between_opening_and_holding_is_not_written_to(tmp_path: Path, monkeypatch):
    """Opening the log and taking the hold on it are two steps. Between them
    another process cuts the file, compresses it (nobody holds it yet) and
    removes the plain one: the descriptor then names a file no path leads
    to. The writer must see that and open the live file — every time it opens."""
    path = tmp_path / "sp.log"
    path.write_text("m 0 \n")
    passes: list[dict[str, int]] = []

    def cut_and_compress(name: str) -> None:
        if name == "opened" and len(passes) < 3:
            os.replace(path, path.with_name(f"sp-20261214T00000{len(passes)}.000000Z-1-1.log"))
            path.write_text(f"n {len(passes)} \n")               # the other process goes on in a new live file
            passes.append(logbook.keep_archives(path))

    monkeypatch.setattr(logbook, "_stage", cut_and_compress)
    mine = logbook.ArchivingFileHandler(path, max_bytes=10**9)     # opens: cut under it three times running
    mine.setFormatter(logging.Formatter("%(message)s"))
    log = logging.getLogger("test.open-gap")
    log.addHandler(mine)
    log.setLevel(logging.INFO)
    log.propagate = False
    try:
        # POSIX: nobody holds the file yet, each pass compresses and removes it. Windows: the open
        # handle is the hold already — each pass waits for the file just cut and compresses the one before.
        free = os.name != "nt"
        quiet = {"pruned": 0, "busy": 0, "differ": 0}
        assert passes == [{"compressed": n, "waiting": 0 if free else 1, **quiet} for n in ([1, 1, 1] if free else [0, 1, 1])]
        assert logbook.keep_archives(path) == {"compressed": 0 if free else 1, "waiting": 0, **quiet}
        assert [file.suffix for file in logbook.log_files(path)] == [".gz", ".gz", ".gz", ".log"]
        assert logbook.keep_archives(path) == {"compressed": 0, "waiting": 0, **quiet}     # nothing more to do
        log.info("m 1 ")
        assert mine._fd is not None and os.fstat(mine._fd).st_nlink == 1
        assert os.fstat(mine._fd).st_ino == path.stat().st_ino
        assert _lines_of(path, [0]) == {"m": [0, 1], "n": [0, 1, 2]}
        assert path.read_text() == "n 2 \nm 1 \n"
        assert logbook.keep_archives(path) == {"compressed": 0, "waiting": 0, **quiet}
        assert _lines_of(path, [0]) == {"m": [0, 1], "n": [0, 1, 2]} and path.read_text() == "n 2 \nm 1 \n"
    finally:
        log.removeHandler(mine)
        mine.close()


def test_a_file_cut_but_not_yet_compressed_between_opening_and_holding_is_let_go(tmp_path: Path, monkeypatch):
    """The same gap, the other half: the file was cut and still lies there
    plain. The writer must not keep it either — the line goes to the live file."""
    path = tmp_path / "sp.log"
    path.write_text("m 0 \n")
    cut: list[Path] = []

    def cut_only(name: str) -> None:
        if name == "opened" and not cut:
            cut.append(path.with_name("sp-20261214T000000.000000Z-1-1.log"))
            os.replace(path, cut[0])
            path.write_text("n 0 \n")                           # the other process goes on in a new live file

    monkeypatch.setattr(logbook, "_stage", cut_only)
    mine = logbook.ArchivingFileHandler(path, max_bytes=10**9)
    mine.setFormatter(logging.Formatter("%(message)s"))
    try:
        mine.emit(logging.LogRecord("t", logging.INFO, "", 0, "m 1 ", None, None))
        assert cut[0].read_text() == "m 0 \n" and path.read_text() == "n 0 \nm 1 \n"
        assert logbook.keep_archives(path)["compressed"] == 1                  # nobody holds the archive
        assert _lines_of(path, [0]) == {"m": [0, 1], "n": [0]}
    finally:
        mine.close()


def _two_on_one_file(path: Path) -> tuple[logbook.ArchivingFileHandler, logbook.ArchivingFileHandler]:
    mine, other = logbook.ArchivingFileHandler(path, max_bytes=0), logbook.ArchivingFileHandler(path, max_bytes=1)
    for handler in (mine, other):
        handler.setFormatter(logging.Formatter("%(message)s"))
    return mine, other


def _say(handler: logbook.ArchivingFileHandler, text: str) -> None:
    handler.handle(logging.LogRecord("t", logging.INFO, "", 0, text, None, None))


def test_a_file_cut_in_every_gap_between_opening_and_holding_still_gets_the_line(tmp_path: Path, monkeypatch):
    """A neighbour that cuts the file each time this writer has opened and
    not yet held it. The last try settles for the cut file: it still has
    its name and is held, so it is not compressed and the line stays. The
    line is written, once; nothing is dropped."""
    path = tmp_path / "sp.log"
    mine, other = _two_on_one_file(path)
    busy, said = [False], [1]

    def neighbour_writes(name: str) -> None:
        if name == "opened" and not busy[0]:
            busy[0] = True
            try:
                _say(other, f"n {said[0]} ")           # every line of it cuts the file (max_bytes=1)
                said[0] += 1
            finally:
                busy[0] = False

    try:
        _say(other, "n 0 ")
        monkeypatch.setattr(logbook, "_stage", neighbour_writes)
        for number in range(3):
            _say(mine, f"m {number} ")
        monkeypatch.setattr(logbook, "_stage", lambda name: None)
        assert mine.dropped == 0 and mine._fd is not None
        assert said[0] == 1 + 3 * logbook._REOPEN_TRIES                      # the gap was used on every try
        assert logbook.keep_archives(path)["waiting"] == 1                 # the cut file a writer holds is not compressed
        _say(mine, "m 3 ")                                                  # … lets go of it, finds the live file
        assert _lines_of(path, [0]) == {"m": [0, 1, 2, 3], "n": list(range(said[0]))}
        logbook.keep_archives(path)
        assert _lines_of(path, [0]) == {"m": [0, 1, 2, 3], "n": list(range(said[0]))}
    finally:
        mine.close()
        other.close()


def test_a_line_the_file_never_takes_is_counted_and_goes_to_stderr_and_the_next_is_written(tmp_path: Path, monkeypatch, capsys):
    """The edge of the promise: on every try the file was cut, compressed and
    removed between opening and holding. The line is not in the file — and
    not lost without a word; the handler lives; the next line is written."""
    path = tmp_path / "sp.log"
    opened = [0]

    def count(name: str) -> None:
        opened[0] += name == "opened"

    monkeypatch.setattr(logbook, "_stage", count)
    monkeypatch.setattr(logbook, "_hold_shared", lambda fd: False)          # the file is another's, every time
    monkeypatch.setattr(logging, "raiseExceptions", False)
    mine = logbook.ArchivingFileHandler(path, max_bytes=0)                  # does not raise, does not wait
    mine.setFormatter(logging.Formatter("%(message)s"))
    try:
        assert mine._fd is None and mine.dropped == 0 and opened[0] == logbook._REOPEN_TRIES
        capsys.readouterr()
        _say(mine, "m 0 /ws/terminal/x?token=sample-open-token&cols=80")
        said = capsys.readouterr()
        assert mine.dropped == 1 and opened[0] == 2 * logbook._REOPEN_TRIES
        assert said.out == "" and said.err.count("\n") == 1
        assert "m 0 /ws/terminal/x?token=…&cols=80" in said.err and "FileKeptChanging" in said.err
        if "sample-open-token" in said.err:
            pytest.fail("the fallback line exposed a query token", pytrace=False)
        assert path.read_bytes() == b""
        monkeypatch.undo()                                                  # the neighbour calms down
        _say(mine, "m 1 ")
        assert mine.dropped == 1 and capsys.readouterr().err == ""
        assert path.read_text() == "m 1 \n" and [f.name for f in logbook.log_files(path)] == ["sp.log"]
    finally:
        mine.close()


def test_a_failure_to_cut_after_the_line_was_written_is_not_a_dropped_line(tmp_path: Path, monkeypatch, capsys):
    """The line is written, the file is full, it is cut — and the new file
    cannot be held on any try. That is a failure of maintenance: the line
    is in the archive once, it is not counted as dropped and not repeated
    on stderr; the next line is written."""
    path = tmp_path / "sp.log"
    mine = logbook.ArchivingFileHandler(path, max_bytes=1)
    mine.setFormatter(logging.Formatter("%(message)s"))
    monkeypatch.setattr(logging, "raiseExceptions", False)
    try:
        capsys.readouterr()
        monkeypatch.setattr(logbook, "_hold_shared", lambda fd: False)
        _say(mine, "m 0 /ws/terminal/x?token=sample-cut-token")
        monkeypatch.undo()
        said = capsys.readouterr()
        assert (mine.dropped, mine.cut_failures) == (0, 1)
        assert said.out == "" and said.err.count("\n") == 1 and "FileKeptChanging" in said.err
        assert "m 0" not in said.err and "sample-cut-token" not in said.err
        archives = [file for file in logbook.log_files(path) if file != path]
        assert [file.read_text() for file in archives] == ["m 0 /ws/terminal/x?token=sample-cut-token\n"]
        _say(mine, "m 1 ")
        assert (mine.dropped, mine.cut_failures) == (0, 1) and capsys.readouterr().err == ""
        logbook.keep_archives(path)
        from backend.hookshared import server_log_lines
        every = [line for file in logbook.log_files(path) for line in server_log_lines(file)]
        assert every == ["m 0 /ws/terminal/x?token=sample-cut-token", "m 1 "]
    finally:
        mine.close()


def test_a_folder_that_cannot_be_written_still_refuses_the_handler(tmp_path: Path):
    with pytest.raises(OSError):
        logbook.ArchivingFileHandler(tmp_path / "no-such-folder" / "sp.log")


def test_what_the_work_under_the_maintenance_lock_raises_reaches_the_caller(tmp_path: Path):
    path = tmp_path / "sp.log"
    for error in (OSError("disk"), ValueError("other")):
        with pytest.raises(type(error), match=str(error)):
            with logbook._maintenance(path) as held:
                assert held
                raise error
        with logbook._maintenance(path) as held:                               # … and the lock is free again
            assert held


@pytest.mark.parametrize("limits", [{"max_days": 1}, {"max_mb": 1}, {"max_days": 1, "max_mb": 1}])
def test_a_pair_that_differs_is_kept_whole_whatever_the_limits(tmp_path: Path, limits: dict[str, int]):
    """A compressed file beside its plain one is not an archive yet: a limit
    never removes it, whether the two differ or a writer still holds the plain one."""
    path = tmp_path / "sp.log"
    path.write_text("live\n")
    big = "x" * 2_000_000 + "\n"
    import random
    noise = "".join(random.Random(7).choices("abcdefghijklmnop", k=3_000_000))     # does not compress below 1 MB
    plain = _archive(path, "20240101T000000.000001Z", noise + "A\n")
    packed = _archive(path, "20240101T000000.000001Z", noise + "B\n", packed=True)
    old = _archive(path, "20240102T000000.000000Z", big, packed=True)             # a whole old archive: the limit's
    assert packed.stat().st_size > 1024 * 1024
    done = logbook.keep_archives(path, now=1797230000.0, **limits)
    assert done["differ"] == 1
    assert plain.exists() and packed.exists(), done
    assert old.exists() == ("max_days" not in limits) and done["pruned"] == int("max_days" in limits)


def _packed_of_size(path: Path, day: int, megabytes: float) -> Path:
    """A compressed archive of ``megabytes`` on disk as the pruning counts it (a sparse file: no megabytes are written)."""
    file = path.with_name(f"sp-202612{day:02d}T000000.000000Z-1-0.log.gz")
    with open(file, "wb") as out:
        out.truncate(int(megabytes * 1024 * 1024))
    return file


def test_by_default_archives_cap_at_fifty_mb_and_bare_pass_removes_nothing(tmp_path: Path):
    """Default archive limit is 50 MB of compressed archives (0 days). A bare ``keep_archives``
    pass given no limit still removes nothing. At 50 MB: twelve archives of five megabytes are
    sixty, the two oldest go, the rest — fifty in all — stay, the newest among them."""
    assert (logbook.DEFAULT_ARCHIVE_DAYS, logbook.DEFAULT_ARCHIVE_MAX_MB) == (0, 50)
    from datetime import datetime, timezone

    path = tmp_path / "sp.log"
    path.write_text("live\n")
    files = [_packed_of_size(path, day, 5) for day in range(1, 13)]
    long_after = datetime(2030, 1, 1, tzinfo=timezone.utc).timestamp()
    assert logbook.keep_archives(path, now=long_after)["pruned"] == 0 and all(file.exists() for file in files)
    assert logbook.keep_archives(path, max_mb=logbook.DEFAULT_ARCHIVE_MAX_MB, now=long_after)["pruned"] == 2
    assert [file.exists() for file in files] == [False, False] + [True] * 10
    assert sum(file.stat().st_size for file in files[2:]) == 50 * 1024 * 1024
    assert logbook.keep_archives(path, max_mb=50, now=long_after)["pruned"] == 0   # at the limit is within it
    assert path.read_text() == "live\n"                                        # the live file is not counted, not touched
    assert logbook.keep_archives(path, max_mb=0, now=long_after)["pruned"] == 0 and files[2].exists()   # 0: no limit


@pytest.mark.parametrize("chosen", [0, 100, 50, 20])
def test_nothing_is_removed_before_the_settings_are_read(tmp_path: Path, chosen):
    """The handler lives from the import of the server; the operator's limit arrives later. Sixty
    megabytes of archives: every pass before the limit is known removes nothing — whatever the
    operator chose, "no limit" above all — and the first pass after it removes by that choice only."""
    path = tmp_path / "sp.log"
    files = [_packed_of_size(path, day, 5) for day in range(1, 13)]
    mine = logbook.ArchivingFileHandler(path)
    try:
        assert mine.tick()["pruned"] == 0 and mine.tick()["pruned"] == 0
        assert all(file.exists() for file in files)
        mine.set_retention(max_days=0, max_mb=chosen)
        gone = {0: 0, 100: 0, 50: 2, 20: 8}[chosen]
        assert mine.tick()["pruned"] == gone
        assert [file.exists() for file in files] == [False] * gone + [True] * (12 - gone)
    finally:
        mine.close()


#: What the settings file holds for the two limits: explicit megabytes, or no key stored.
STORED = {
    "0": {"storage": {"server_log_max_mb": 0}},
    "100": {"storage": {"server_log_max_mb": 100}},
    "50": {"storage": {"server_log_max_mb": 50}},
    "20": {"storage": {"server_log_max_mb": 20, "server_log_days": 0}},
    "no key": {"terminal": {}},
    "empty": {},
    "empty storage": {"storage": {}},
}
#: The state of the data folder / settings entry when the server inspects it → are the limits known.
#: Every "not known" case must yield known=False, non-empty reason, and 0 archive removals.
FILE_STATES = {
    "read whole": True,
    "no file": True,
    "symlink to live file": True,
    "symlink to unavailable target": False,
    "symlink to unreadable file": False,
    "directory in place of file": False,
    "no data folder": False,
    "the data folder a file": False,
    "data folder unreadable": False,
    "cannot be opened": False,
    "cut short": False,
    "not an object": False,
    "empty file": False,
    "the section a list": False,
    "the section null": False,
    "megabytes a word": False,
    "megabytes negative": False,
    "megabytes true": False,
    "megabytes float": False,
    "megabytes null": False,
    "days a word": False,
    "megabytes past the maximum": False,
}


def _try_symlink(link: Path, target: Path) -> bool:
    try:
        link.symlink_to(target)
        return True
    except (OSError, NotImplementedError):
        return False


def _settings_in_state(root: Path, stored: dict, state: str, monkeypatch) -> bool:
    """Prepare ``root`` in ``state``; returns False only if symlinks are unsupported on this host."""
    from backend import app_settings

    file = root / app_settings.SETTINGS_FILENAME
    text = json.dumps(stored)
    bad = {
        "megabytes a word": {"server_log_max_mb": "fifty"},
        "megabytes negative": {"server_log_max_mb": -1},
        "megabytes true": {"server_log_max_mb": True},
        "megabytes float": {"server_log_max_mb": 50.5},
        "megabytes null": {"server_log_max_mb": None},
        "days a word": {"server_log_days": "week"},
        "megabytes past the maximum": {"server_log_max_mb": 10**9},
    }
    if state == "no file":
        return True
    if state == "no data folder":       # a drive that is not mounted is not a new install
        root.rmdir()
        return True
    if state == "the data folder a file":
        root.rmdir()
        root.write_text("", encoding="utf-8")
        return True
    if state == "data folder unreadable":
        real_scandir = os.scandir

        def denied(path="."):
            if Path(path) == root:
                raise PermissionError(13, "Permission denied", str(path))
            return real_scandir(path)

        monkeypatch.setattr(os, "scandir", denied)
        return True
    if state == "directory in place of file":
        file.mkdir()
        return True
    if state == "symlink to unavailable target":
        return _try_symlink(file, root.parent / "unmounted" / app_settings.SETTINGS_FILENAME)
    if state == "symlink to live file":
        target = root.parent / "real-settings.json"
        target.write_text(text, encoding="utf-8")
        return _try_symlink(file, target)
    if state == "symlink to unreadable file":
        target = root.parent / "secret-settings.json"
        target.write_text(text, encoding="utf-8")
        if not _try_symlink(file, target):
            return False

        def refused(path, *args, **kwargs):
            raise PermissionError(13, "Permission denied", str(path))

        monkeypatch.setattr(app_settings, "safe_read_json", refused)
        return True
    if state == "cut short":
        text = text[: max(1, len(text) // 2)] if len(text) > 2 else "{"
    elif state == "not an object":
        text = json.dumps([stored])
    elif state == "empty file":
        text = ""
    elif state == "the section a list":
        text = json.dumps({**stored, "storage": []})
    elif state == "the section null":
        text = json.dumps({**stored, "storage": None})
    elif state in bad:
        text = json.dumps({**stored, "storage": {**stored.get("storage", {}), **bad[state]}})
    file.write_text(text, encoding="utf-8")
    if state == "cannot be opened":
        def refused(path, *args, **kwargs):
            raise PermissionError(13, "Permission denied", str(path))
        monkeypatch.setattr(app_settings, "safe_read_json", refused)
    return True


@pytest.mark.parametrize("state", FILE_STATES)
@pytest.mark.parametrize("stored", STORED)
def test_an_archive_is_removed_only_when_the_limit_is_positively_known(tmp_path: Path, monkeypatch, stored, state):
    """Stored value × filesystem/JSON state of settings.json.

    The 50 MB default applies ONLY when positively proven absent of a stored override:
    either settings.json is absent from os.scandir(data_root) or settings.json is read and parsed
    whole without the server_log_max_mb key. Every unreadable, broken, dangling-link, directory,
    or invalid-value state yields known=False with a reason and removes 0 archives (while still
    compressing cut files)."""
    from backend import app_settings

    root = tmp_path / "data"
    root.mkdir()
    if not _settings_in_state(root, STORED[stored], state, monkeypatch):
        pytest.skip("a symlink needs privileges on Windows")
    expected_known = FILE_STATES[state]
    if state == "no file":
        expected_mb = logbook.DEFAULT_ARCHIVE_MAX_MB
    else:
        expected_mb = STORED[stored].get("storage", {}).get("server_log_max_mb", logbook.DEFAULT_ARCHIVE_MAX_MB)

    # First verify the core data-safety invariant: how many archives get deleted.
    path = tmp_path / "log" / "sp.log"
    path.parent.mkdir()
    files = [_packed_of_size(path, day, 5) for day in range(1, 13)]
    plain = None if expected_known else _archive(path, "20261214T000000.000000Z", "compress me even when limit unknown\n")
    mine = logbook.ArchivingFileHandler(path)
    asked, real = [], Path.unlink
    monkeypatch.setattr(
        Path,
        "unlink",
        lambda self, *a, **kw: (asked.append(self.name) if self.suffix == ".gz" else None, real(self, *a, **kw))[1],
    )
    try:
        mine.set_retention(max_days=0, max_mb=50)          # known before, by an earlier read
        mine.set_retention_source(app_settings.server_log_limit_source(root))
        result = mine.tick()
    finally:
        mine.close()
    if plain is not None:
        assert result["compressed"] == 1 and not plain.exists()   # compression continues even when limit is unknown
    gone = {0: 0, 100: 0, 50: 2, 20: 8}[expected_mb] if expected_known else 0
    if not expected_known or expected_mb in (0, 100):
        assert asked == [], f"deleted {len(asked)} archive(s) when 0 allowed (state={state!r}, stored={stored!r}): {asked}"
    assert result["pruned"] == gone and len(asked) == gone
    assert [file.exists() for file in files] == [False] * gone + [True] * (12 - gone)

    limit_state = app_settings.server_log_limit_state(root)
    limits = app_settings.server_log_limits(root)
    assert limits == limit_state.limits
    assert limit_state.known is expected_known
    if expected_known:
        assert limits == (0, expected_mb) and limit_state.reason == ""
    else:
        assert limits is None and limit_state.max_mb is None and limit_state.reason

    # All readers of the limit agree: load() and describe() never fall back to 50 MB on unknown.
    if root.is_dir() and state != "data folder unreadable":
        loaded = app_settings.load(root)
        assert app_settings.SERVER_LOG_MAX_MB in loaded
        assert loaded[app_settings.SERVER_LOG_MAX_MB] == (expected_mb if expected_known else None)
        described = app_settings.describe(root)
        assert described["server_log_limit"]["known"] is expected_known
        spec = next(
            s for g in described["groups"] for s in g["settings"] if s["key"] == app_settings.SERVER_LOG_MAX_MB
        )
        assert spec["value"] == (expected_mb if expected_known else None)
        assert bool(spec.get("unknown")) is (not expected_known)


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                    reason="needs a file its owner cannot read")
def test_real_chmod_unreadable_file_and_unreadable_data_folder_remove_nothing(tmp_path: Path):
    """Real OS permissions (chmod 000, no monkeypatching) on both settings.json and data_root."""
    from backend import app_settings

    # 1. Unreadable settings.json
    root1 = tmp_path / "data1"
    root1.mkdir()
    settings1 = root1 / app_settings.SETTINGS_FILENAME
    settings1.write_text(json.dumps({"storage": {"server_log_max_mb": 0}}), encoding="utf-8")
    os.chmod(settings1, 0o000)
    log1 = tmp_path / "log1" / "sp.log"
    log1.parent.mkdir()
    files1 = [_packed_of_size(log1, day, 5) for day in range(1, 13)]
    mine1 = logbook.ArchivingFileHandler(log1)
    try:
        mine1.set_retention_source(app_settings.server_log_limit_source(root1))
        pruned1 = mine1.tick()["pruned"]
        assert pruned1 == 0 and all(f.exists() for f in files1), f"deleted {pruned1} archive(s) on chmod-000 settings.json"
        state1 = app_settings.server_log_limit_state(root1)
        assert not state1.known and "permission denied" in state1.reason
    finally:
        os.chmod(settings1, 0o644)
        mine1.close()

    # 2. Unreadable data_root (os.scandir fails with PermissionError)
    root2 = tmp_path / "data2"
    root2.mkdir()
    os.chmod(root2, 0o000)
    log2 = tmp_path / "log2" / "sp.log"
    log2.parent.mkdir()
    files2 = [_packed_of_size(log2, day, 5) for day in range(1, 13)]
    mine2 = logbook.ArchivingFileHandler(log2)
    try:
        mine2.set_retention_source(app_settings.server_log_limit_source(root2))
        pruned2 = mine2.tick()["pruned"]
        assert pruned2 == 0 and all(f.exists() for f in files2), f"deleted {pruned2} archive(s) on chmod-000 data_root"
        state2 = app_settings.server_log_limit_state(root2)
        assert not state2.known and "permission denied" in state2.reason
    finally:
        os.chmod(root2, 0o755)
        mine2.close()


@pytest.mark.skipif(sys.platform != "win32", reason="a file held open without sharing exists on Windows only")
def test_windows_unreadable_settings_file_held_without_sharing_removes_nothing(tmp_path: Path):
    """Windows OS counterpart to chmod-000: settings.json held open with dwShareMode=0
    (real ERROR_SHARING_VIOLATION / PermissionError, no monkeypatching) removes 0 archives."""
    import ctypes
    from ctypes import wintypes
    from backend import app_settings

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    root = tmp_path / "data"
    root.mkdir()
    settings = root / app_settings.SETTINGS_FILENAME
    settings.write_text(json.dumps({"storage": {"server_log_max_mb": 0}}), encoding="utf-8")
    log = tmp_path / "log" / "sp.log"
    log.parent.mkdir()
    files = [_packed_of_size(log, day, 5) for day in range(1, 13)]
    GENERIC_READ, OPEN_EXISTING = 0x80000000, 3
    handle = kernel32.CreateFileW(str(settings), GENERIC_READ, 0, None, OPEN_EXISTING, 0, None)
    assert handle not in (None, wintypes.HANDLE(-1).value), ctypes.get_last_error()
    mine = logbook.ArchivingFileHandler(log)
    try:
        with pytest.raises(PermissionError):
            settings.read_text(encoding="utf-8")
        mine.set_retention_source(app_settings.server_log_limit_source(root))
        pruned = mine.tick()["pruned"]
        assert pruned == 0 and all(f.exists() for f in files), (
            f"deleted {pruned} archive(s) on Windows unshared settings.json"
        )
        state = app_settings.server_log_limit_state(root)
        assert not state.known and "permission denied" in state.reason
    finally:
        kernel32.CloseHandle(handle)
        mine.close()


def test_settings_appearing_between_scandir_and_read_is_honored(tmp_path: Path, monkeypatch):
    """Settings file created right after the first os.scandir sees it absent: the second scan
    catches it and reads the stored 'no limit' instead of returning the 50 MB default."""
    from backend import app_settings

    root = tmp_path / "data"
    root.mkdir()
    created = [False]

    def appear(stage_name: str) -> None:
        if stage_name == "settings_absent" and not created[0]:
            created[0] = True
            (root / app_settings.SETTINGS_FILENAME).write_text(
                json.dumps({"storage": {"server_log_max_mb": 0}}), encoding="utf-8",
            )

    monkeypatch.setattr(logbook, "_stage", appear)
    log_path = tmp_path / "log" / "sp.log"
    log_path.parent.mkdir()
    files = [_packed_of_size(log_path, day, 5) for day in range(1, 13)]
    mine = logbook.ArchivingFileHandler(log_path)
    try:
        # Read once (during which settings.json appears between scan #1 and scan #2) and apply without re-reading.
        state = app_settings.server_log_limit_state(root)
        if state.known and state.limits is not None:
            mine.set_retention(max_days=state.limits[0], max_mb=state.limits[1])
        else:
            mine.forget_retention()
        pruned = mine.tick()["pruned"]
        assert pruned == 0 and all(f.exists() for f in files), f"deleted {pruned} archive(s) despite settings.json appearing before second scan"
        assert created[0] and state.known and state.limits == (0, 0)
    finally:
        mine.close()


@pytest.mark.parametrize("late_change", ["save_zero", "corrupt_json", "broken_link"])
def test_settings_changing_between_initial_check_and_unlink_stops_pruning(tmp_path: Path, monkeypatch, late_change: str):
    """A new install initially reads 50 MB. Right before _prune calls unlink, the operator saves
    'no limit' (or settings break): _prune re-checks the limit before every unlink and deletes 0."""
    from backend import app_settings

    root = tmp_path / "data"
    root.mkdir()
    log_path = tmp_path / "log" / "sp.log"
    log_path.parent.mkdir()
    files = [_packed_of_size(log_path, day, 5) for day in range(1, 13)]
    mine = logbook.ArchivingFileHandler(log_path)
    try:
        initial = mine.set_retention_source(app_settings.server_log_limit_source(root))
        assert initial.known and initial.limits == (0, 50)
        fired = [False]

        def mutate_before_unlink(stage_name: str) -> None:
            if stage_name != "before_prune_unlink" or fired[0]:
                return
            fired[0] = True
            settings_file = root / app_settings.SETTINGS_FILENAME
            if late_change == "save_zero":
                app_settings.save(root, {app_settings.SERVER_LOG_MAX_MB: 0})
            elif late_change == "corrupt_json":
                settings_file.write_text("{broken", encoding="utf-8")
            elif late_change == "broken_link":
                if not _try_symlink(settings_file, root.parent / "missing-target.json"):
                    pytest.skip("a symlink needs privileges on Windows")

        monkeypatch.setattr(logbook, "_stage", mutate_before_unlink)
        result = mine.tick()
        assert fired[0]
        assert result["pruned"] == 0 and all(f.exists() for f in files), (
            f"deleted {result['pruned']} archive(s) after late_change={late_change!r} before unlink"
        )
    finally:
        mine.close()


def test_in_flight_settings_save_blocks_pruning(tmp_path: Path):
    """While app_settings.save() holds its write guard (or another process holds settings.json.lock),
    pruning does not delete any archive."""
    from backend import app_settings

    root = tmp_path / "data"
    root.mkdir()
    log_path = tmp_path / "log" / "sp.log"
    log_path.parent.mkdir()
    files = [_packed_of_size(log_path, day, 5) for day in range(1, 13)]
    mine = logbook.ArchivingFileHandler(log_path)
    try:
        mine.set_retention_source(app_settings.server_log_limit_source(root))
        with app_settings._SETTINGS_WRITE_LOCK:
            pruned = mine.tick()["pruned"]
            assert pruned == 0 and all(f.exists() for f in files), f"deleted {pruned} archive(s) while settings save held lock"
    finally:
        mine.close()

    if app_settings.fcntl is not None:
        from backend.file_safety import acquire_flock, lock_path

        with acquire_flock(lock_path(root / app_settings.SETTINGS_FILENAME)):
            state = app_settings.server_log_limit_state(root)
            assert not state.known and state.reason == "settings file is being saved"


@pytest.mark.parametrize("mode", ["forget_and_swap", "forget_only", "static_forget"])
def test_concurrent_retention_swap_or_forget_during_prune_cancels_stale_pass(tmp_path: Path, monkeypatch, mode: str):
    """Critic R1 finding 1: if another thread calls forget_retention() or switches to a new
    data_root with 0 limit during _prune (at before_prune_unlink), the stale pass must cancel
    without calling unlink and must NOT overwrite limit_state back to the old (0, 50)."""
    from backend import app_settings

    root_old = tmp_path / "old_root"
    root_zero = tmp_path / "zero_root"
    root_old.mkdir()
    root_zero.mkdir()
    (root_old / app_settings.SETTINGS_FILENAME).write_text("{}", encoding="utf-8")
    (root_zero / app_settings.SETTINGS_FILENAME).write_text(
        json.dumps({"storage": {"server_log_max_mb": 0}}), encoding="utf-8",
    )
    log_path = tmp_path / "log" / "sp.log"
    log_path.parent.mkdir()
    files = [_packed_of_size(log_path, day, 5) for day in range(1, 13)]
    asked, real = [], Path.unlink
    monkeypatch.setattr(
        Path,
        "unlink",
        lambda self, *a, **kw: (asked.append(self.name) if self.suffix == ".gz" else None, real(self, *a, **kw))[1],
    )
    mine = logbook.ArchivingFileHandler(log_path)
    try:
        if mode == "static_forget":
            mine.set_retention(max_days=0, max_mb=50)
        else:
            mine.set_retention_source(app_settings.server_log_limit_source(root_old))
        assert mine.current_retention_state().limits == (0, 50)
        fired = [False]

        def swap_from_other_thread(stage_name: str) -> None:
            if stage_name != "before_prune_unlink" or fired[0]:
                return
            fired[0] = True
            done = threading.Event()

            def worker() -> None:
                mine.forget_retention(reason="switching data folder")
                if mode == "forget_and_swap":
                    mine.set_retention_source(app_settings.server_log_limit_source(root_zero))
                    assert mine.current_retention_state().limits == (0, 0)
                else:
                    assert mine.current_retention_state().limits is None
                done.set()

            t = threading.Thread(target=worker)
            t.start()
            assert done.wait(5.0)
            t.join(5.0)

        monkeypatch.setattr(logbook, "_stage", swap_from_other_thread)
        result = mine.tick()
        assert fired[0]
        assert asked == [] and result["pruned"] == 0, f"stale pass deleted archives ({mode}): {asked}"
        assert all(f.exists() for f in files)
        expected_after = (0, 0) if mode == "forget_and_swap" else None
        assert mine.current_retention_state().limits == expected_after
        # Subsequent tick must also delete nothing.
        monkeypatch.setattr(logbook, "_stage", lambda name: None)
        assert mine.tick()["pruned"] == 0 and asked == [] and all(f.exists() for f in files)
    finally:
        mine.close()


def test_cross_process_settings_lock_held_across_read_and_unlink(tmp_path: Path, monkeypatch):
    """Critic R1 finding 2: the file lock shared with edit_json (settings.json.lock) must be held
    continuously from before the final settings read until after path.unlink() — and if another
    process holds that lock via ``hookshared.lock_file`` before pruning enters the guard, 0
    archives are deleted. Runs natively on Linux, macOS (fcntl.flock) and Windows (msvcrt.locking)."""
    from backend import app_settings, hookshared
    from backend.file_safety import lock_path

    # 1. A real second process holds settings.json.lock via hookshared.lock_file (the same mechanism
    #    edit_json uses) at before_prune_unlink -> 0 unlinks on Linux, macOS and Windows.
    root1 = tmp_path / "data1"
    root1.mkdir()
    (root1 / app_settings.SETTINGS_FILENAME).write_text("{}", encoding="utf-8")
    lock1 = lock_path(root1 / app_settings.SETTINGS_FILENAME)
    lock1.write_text("", encoding="utf-8")
    log1 = tmp_path / "log1" / "sp.log"
    log1.parent.mkdir()
    files1 = [_packed_of_size(log1, day, 5) for day in range(1, 13)]
    asked1, real_unlink = [], Path.unlink
    monkeypatch.setattr(
        Path,
        "unlink",
        lambda self, *a, **kw: (asked1.append(self.name) if self.suffix == ".gz" else None, real_unlink(self, *a, **kw))[1],
    )
    mine1 = logbook.ArchivingFileHandler(log1)
    backend_dir = str(Path(__file__).resolve().parents[1])
    holder_code = (
        "import sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from backend.hookshared import lock_file\n"
        "with lock_file(sys.argv[2], timeout_s=5.0) as (_, held):\n"
        "    assert held\n"
        "    print('HELD', flush=True)\n"
        "    sys.stdin.read()\n"
    )
    holders: list[subprocess.Popen[str]] = []
    try:
        mine1.set_retention_source(app_settings.server_log_limit_source(root1))

        def grab_lock(stage_name: str) -> None:
            if stage_name == "before_prune_unlink" and not holders:
                proc = subprocess.Popen(
                    [sys.executable, "-c", holder_code, backend_dir, str(lock1)],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                holders.append(proc)
                assert proc.stdout is not None
                line = proc.stdout.readline().strip()
                assert line == "HELD", f"lock holder process failed: {line!r} stderr={proc.stderr.read() if proc.stderr else ''}"

        monkeypatch.setattr(logbook, "_stage", grab_lock)
        result1 = mine1.tick()
        assert holders
        assert asked1 == [] and result1["pruned"] == 0, f"deleted archives while external process held lock: {asked1}"
        assert all(f.exists() for f in files1)
    finally:
        for proc in holders:
            if proc.stdin is not None:
                proc.stdin.close()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        mine1.close()

    # 2. During safe_read_json after before_prune_unlink, an independent handle MUST NOT be able to
    #    acquire an exclusive lock on settings.json.lock (proving the lock is held across read -> unlink).
    root2 = tmp_path / "data2"
    root2.mkdir()
    (root2 / app_settings.SETTINGS_FILENAME).write_text("{}", encoding="utf-8")
    lock2 = lock_path(root2 / app_settings.SETTINGS_FILENAME)
    lock2.write_text("", encoding="utf-8")
    log2 = tmp_path / "log2" / "sp.log"
    log2.parent.mkdir()
    _ = [_packed_of_size(log2, day, 5) for day in range(1, 13)]
    mine2 = logbook.ArchivingFileHandler(log2)
    try:
        mine2.set_retention_source(app_settings.server_log_limit_source(root2))
        after_stage = [False]
        external_blocked = []
        real_read = app_settings.safe_read_json

        def mark_stage(stage_name: str) -> None:
            if stage_name == "before_prune_unlink":
                after_stage[0] = True

        def probe_lock_during_read(path, *args, **kwargs):
            if after_stage[0] and Path(path) == root2 / app_settings.SETTINGS_FILENAME:
                with open(lock2, "r+b") as probe_fh:
                    got = hookshared.try_lock(probe_fh)
                    if got:
                        hookshared.unlock(probe_fh)
                    external_blocked.append(not got)
            return real_read(path, *args, **kwargs)

        monkeypatch.setattr(logbook, "_stage", mark_stage)
        monkeypatch.setattr(app_settings, "safe_read_json", probe_lock_during_read)
        mine2.tick()
        assert external_blocked and all(external_blocked), (
            f"external non-blocking lock succeeded during safe_read_json before unlink: {external_blocked}"
        )
    finally:
        mine2.close()


def test_create_app_product_path_honors_stored_zero_existing_install_new_install_and_unknown(tmp_path: Path, monkeypatch):
    """Full product path through create_app():
    - before startup reads settings: 0 deleted;
    - operator's folder with stored 0 (and 60 MB of archives): 0 deleted;
    - existing folder with settings.json lacking the key: 2 oldest deleted (50 MB default);
    - new folder without settings.json: 2 oldest deleted (50 MB default);
    - broken settings.json / dangling symlink: 0 deleted, /api/logs and /api/settings report unknown + reason."""
    from backend import app_settings

    root_logger = logging.getLogger()
    before_handlers = list(root_logger.handlers)

    def run_server_case(name: str, setup_data) -> tuple[int, list[Path], dict, dict]:
        case_dir = tmp_path / name
        data_root = case_dir / "data"
        log_dir = case_dir / "logs"
        data_root.mkdir(parents=True)
        log_dir.mkdir(parents=True)
        setup_data(data_root)
        log_file = log_dir / "sp.log"
        archives = [_packed_of_size(log_file, day, 5) for day in range(1, 13)]
        monkeypatch.setenv("SP_LOG_DIR", str(log_dir))
        for h in list(root_logger.handlers):
            root_logger.removeHandler(h)
        logbook._FILE_HANDLER = None
        logbook.LOG_FILE = None
        logbook.install(file=True)
        fh = logbook._FILE_HANDLER
        assert fh is not None
        try:
            # Before create_app enters lifespan (handler installed, settings not read yet): 0 deletions.
            assert logbook.retention() is None
            assert fh.tick()["pruned"] == 0 and all(f.exists() for f in archives)
            app = create_app(data_root=data_root, watch=False)
            with TestClient(app) as client:
                # The background keeper wakes on configure_retention; run tick until not busy so pruning has settled.
                for _ in range(50):
                    if not fh.tick()["busy"]:
                        break
                logs_summary = client.get("/api/logs?limit=5").json()["summary"]
                settings_body = client.get("/api/settings").json()
            # After shutdown: retention is forgotten again.
            assert logbook.retention() is None
            deleted = sum(1 for f in archives if not f.exists())
            return deleted, archives, logs_summary, settings_body
        finally:
            for h in list(root_logger.handlers):
                root_logger.removeHandler(h)
                if h not in before_handlers:
                    h.close()
            for h in before_handlers:
                root_logger.addHandler(h)
            logbook._FILE_HANDLER = None
            logbook.LOG_FILE = None

    # 1. Operator's stored "no limit" (0) with > 50 MB archives -> 0 deleted
    pruned, archives, logs_s, sets_b = run_server_case(
        "stored_zero",
        lambda d: (d / app_settings.SETTINGS_FILENAME).write_text(
            json.dumps({"storage": {"server_log_max_mb": 0}}), encoding="utf-8",
        ),
    )
    assert pruned == 0 and all(f.exists() for f in archives)
    assert logs_s["log_archive_limit_known"] is True and logs_s["log_archive_limit_mb"] == 0
    assert logs_s["log_archive_limit_is_default"] is False
    max_mb_spec = next(s for g in sets_b["groups"] for s in g["settings"] if s["key"] == app_settings.SERVER_LOG_MAX_MB)
    assert max_mb_spec["value"] == 0 and not max_mb_spec.get("unknown")

    # 2. Existing install with valid settings.json lacking the key -> 50 MB default, 2 oldest deleted
    pruned, archives, logs_s, sets_b = run_server_case(
        "existing_no_key",
        lambda d: (d / app_settings.SETTINGS_FILENAME).write_text(
            json.dumps({"terminal": {"font_size": 19}}), encoding="utf-8",
        ),
    )
    assert pruned == 2 and [f.exists() for f in archives] == [False, False] + [True] * 10
    assert logs_s["log_archive_limit_known"] is True and logs_s["log_archive_limit_mb"] == 50
    assert logs_s["log_archive_limit_is_default"] is True
    max_mb_spec = next(s for g in sets_b["groups"] for s in g["settings"] if s["key"] == app_settings.SERVER_LOG_MAX_MB)
    assert max_mb_spec["value"] == 50 and not max_mb_spec.get("unknown")

    # 3. New install (no settings.json) -> 2 oldest deleted, 50 MB kept
    pruned, archives, logs_s, sets_b = run_server_case("new_install", lambda d: None)
    assert pruned == 2 and [f.exists() for f in archives] == [False, False] + [True] * 10
    assert logs_s["log_archive_limit_known"] is True and logs_s["log_archive_limit_mb"] == 50
    assert logs_s["log_archive_limit_is_default"] is True
    max_mb_spec = next(s for g in sets_b["groups"] for s in g["settings"] if s["key"] == app_settings.SERVER_LOG_MAX_MB)
    assert max_mb_spec["value"] == 50 and not max_mb_spec.get("unknown")

    # 4. Corrupt settings.json -> 0 deleted, both /api/logs and /api/settings report unknown + reason (NOT 50)
    pruned, archives, logs_s, sets_b = run_server_case(
        "corrupt_json",
        lambda d: (d / app_settings.SETTINGS_FILENAME).write_text("{corrupt", encoding="utf-8"),
    )
    assert pruned == 0 and all(f.exists() for f in archives)
    assert logs_s["log_archive_limit_known"] is False and logs_s["log_archive_limit_mb"] is None
    assert logs_s["log_archive_limit_is_default"] is False
    assert logs_s["log_archive_limit_reason"] == "settings file is not valid JSON"
    max_mb_spec = next(s for g in sets_b["groups"] for s in g["settings"] if s["key"] == app_settings.SERVER_LOG_MAX_MB)
    assert max_mb_spec["value"] is None and max_mb_spec["unknown"] is True
    assert max_mb_spec["unknown_reason"] == "settings file is not valid JSON"


def test_data_root_swap_forgets_old_limit_before_reading_new_root_settings(tmp_path: Path, monkeypatch):
    """Switching data_root from a new-install folder (50 MB) to a folder with 'no limit' (0):
    during the swap window before the new root's settings are read, the limit is unknown and
    tick() deletes 0 archives."""
    from backend import app_settings

    root_a = tmp_path / "root_a"
    root_b = tmp_path / "root_b"
    log_dir = tmp_path / "logs"
    root_a.mkdir()
    root_b.mkdir()
    log_dir.mkdir()
    (root_b / app_settings.SETTINGS_FILENAME).write_text(
        json.dumps({"storage": {"server_log_max_mb": 0}}), encoding="utf-8",
    )
    log_file = log_dir / "sp.log"

    root_logger = logging.getLogger()
    before_handlers = list(root_logger.handlers)
    monkeypatch.setenv("SP_LOG_DIR", str(log_dir))
    for h in list(root_logger.handlers):
        root_logger.removeHandler(h)
    logbook._FILE_HANDLER = None
    logbook.LOG_FILE = None
    logbook.install(file=True)
    fh = logbook._FILE_HANDLER
    assert fh is not None
    try:
        app = create_app(data_root=root_a, watch=False)
        with TestClient(app):
            for _ in range(50):
                if not fh.tick()["busy"]:
                    break
            assert logbook.retention() == (0, 50)
            # Create 60 MB of archives right before swapping: if the old 50 MB limit is not forgotten
            # before reading root_b's settings, tick_mid_swap deletes 2 archives.
            archives = [_packed_of_size(log_file, day, 5) for day in range(1, 13)]
            mid_swap_state = []
            real_load = app_settings.load

            def tick_mid_swap(data_root: Path):
                if Path(data_root) == root_b:
                    state_now = logbook.retention_state()
                    pruned_now = fh.tick()["pruned"]
                    mid_swap_state.append((state_now, pruned_now))
                return real_load(data_root)

            monkeypatch.setattr(app_settings, "load", tick_mid_swap)
            app.state.swap_data_root(root_b)
            assert all(pruned == 0 for _, pruned in mid_swap_state), f"deleted archives during data_root swap: {mid_swap_state}"
            assert all(f.exists() for f in archives), "archive deleted during data_root swap"
            during_swap = [item for item in mid_swap_state if item[0] is not None and not item[0].known]
            assert during_swap, mid_swap_state
            assert all(state.reason == "switching data folder" and pruned == 0 for state, pruned in during_swap)
            assert logbook.retention() == (0, 0)
            assert fh.tick()["pruned"] == 0 and all(f.exists() for f in archives)
    finally:
        for h in list(root_logger.handlers):
            root_logger.removeHandler(h)
            if h not in before_handlers:
                h.close()
        for h in before_handlers:
            root_logger.addHandler(h)
        logbook._FILE_HANDLER = None
        logbook.LOG_FILE = None


@pytest.mark.parametrize("scenario", ["swap", "http_swap", "reverse_order", "double_swap_aba", "shutdown"])
def test_delayed_settings_save_after_data_root_swap_or_shutdown_cannot_reinstall_old_source(
    tmp_path: Path, monkeypatch, scenario: str,
):
    """Critic R2 + coordinator R3 scenarios:
    - delayed save on root_a finishing AFTER swap_data_root(root_b) (both direct route and real HTTP POST /api/settings);
    - reverse order (swap_data_root(root_b) finishes BEFORE delayed route enters save on stale store_a);
    - double swap A -> B -> A with delayed save from first A after A saved 0;
    - delayed save finishing AFTER server shutdown.
    In every case retention stays bound to the current active root (or None after shutdown) with 0 deletions."""
    from types import SimpleNamespace
    from backend import app_settings
    from backend.routers import settings_api

    root_logger = logging.getLogger()
    before_handlers = list(root_logger.handlers)
    base = tmp_path / scenario
    root_a = base / "root_a"
    root_b = base / "root_b"
    log_dir = base / "logs"
    root_a.mkdir(parents=True)
    root_b.mkdir(parents=True)
    log_dir.mkdir(parents=True)
    (root_b / app_settings.SETTINGS_FILENAME).write_text(
        json.dumps({"storage": {"server_log_max_mb": 0}}), encoding="utf-8",
    )
    log_file = log_dir / "sp.log"

    monkeypatch.setenv("SP_LOG_DIR", str(log_dir))
    for h in list(root_logger.handlers):
        root_logger.removeHandler(h)
    logbook._FILE_HANDLER = None
    logbook.LOG_FILE = None
    logbook.install(file=True)
    fh = logbook._FILE_HANDLER
    assert fh is not None
    asked: list[str] = []
    real_unlink = Path.unlink
    monkeypatch.setattr(
        Path,
        "unlink",
        lambda self, *a, **kw: (asked.append(self.name) if self.suffix == ".gz" else None, real_unlink(self, *a, **kw))[1],
    )
    try:
        app = create_app(data_root=root_a, watch=False)
        saved_event = threading.Event()
        resume_event = threading.Event()
        real_save = app_settings.save

        def delayed_save(data_root: Path, updates: dict):
            out = real_save(data_root, updates)
            if Path(data_root) == root_a and "ui.poll_seconds" in updates and not saved_event.is_set():
                saved_event.set()
                assert resume_event.wait(5.0)
            return out

        monkeypatch.setattr(app_settings, "save", delayed_save)
        result_box: list[dict] = []
        req_error: list[BaseException] = []

        def run_route(req, store) -> None:
            try:
                result_box.append(settings_api.update_settings(req, {"values": {"ui.poll_seconds": 10}}, store))
            except BaseException as exc:  # noqa: BLE001
                req_error.append(exc)

        def run_http(client: TestClient) -> None:
            try:
                resp = client.post("/api/settings", json={"values": {"ui.poll_seconds": 10}})
                assert resp.status_code == 200, resp.text
                result_box.append(resp.json())
            except BaseException as exc:  # noqa: BLE001
                req_error.append(exc)

        def settle_tick() -> int:
            total = 0
            for _ in range(50):
                done = fh.tick()
                total += done["pruned"]
                if not done["busy"]:
                    break
            return total

        with TestClient(app) as client:
            settle_tick()
            assert logbook.retention() == (0, 50)
            store_a = app.state.store
            req = SimpleNamespace(app=app)
            if scenario == "reverse_order":
                archives = [_packed_of_size(log_file, day, 5) for day in range(1, 13)]
                app.state.swap_data_root(root_b)
                assert logbook.retention() == (0, 0)
                resume_event.set()
                run_route(req, store_a)
                assert not req_error and result_box and result_box[0]["saved"] is True
                pruned = settle_tick()
                assert asked == [] and pruned == 0, f"reverse-order stale save deleted: {asked}"
                assert logbook.retention() == (0, 0) and all(f.exists() for f in archives)
            else:
                worker = threading.Thread(
                    target=run_http if scenario == "http_swap" else run_route,
                    args=(client,) if scenario == "http_swap" else (req, store_a),
                )
                worker.start()
                assert saved_event.wait(5.0)
                archives = [_packed_of_size(log_file, day, 5) for day in range(1, 13)]
                if scenario in ("swap", "http_swap"):
                    app.state.swap_data_root(root_b)
                    assert logbook.retention() == (0, 0)
                    resume_event.set()
                    worker.join(5.0)
                    assert not req_error and result_box and result_box[0]["saved"] is True
                    assert app.state.store.data_root == root_b
                    assert app_settings.server_log_limits(root_b) == (0, 0)
                    pruned = settle_tick()
                    assert asked == [] and pruned == 0, (
                        f"delayed save ({scenario}) reinstalled 50 MB over root_b and deleted: {asked}"
                    )
                    assert logbook.retention() == (0, 0) and all(f.exists() for f in archives)
                elif scenario == "double_swap_aba":
                    app.state.swap_data_root(root_b)
                    assert logbook.retention() == (0, 0)
                    real_save(root_a, {app_settings.SERVER_LOG_MAX_MB: 0})
                    app.state.swap_data_root(root_a)
                    assert logbook.retention() == (0, 0)
                    resume_event.set()
                    worker.join(5.0)
                    assert not req_error and result_box and result_box[0]["saved"] is True
                    pruned = settle_tick()
                    assert asked == [] and pruned == 0, f"double swap A->B->A with late save deleted: {asked}"
                    assert logbook.retention() == (0, 0) and all(f.exists() for f in archives)
        if scenario == "shutdown":
            assert logbook.retention() is None
            resume_event.set()
            worker.join(5.0)
            assert not req_error and result_box and result_box[0]["saved"] is True
            pruned = settle_tick()
            assert asked == [] and pruned == 0, f"delayed save after shutdown deleted: {asked}"
            assert logbook.retention() is None and all(f.exists() for f in archives)
    finally:
        monkeypatch.undo()
        for h in list(root_logger.handlers):
            root_logger.removeHandler(h)
            if h not in before_handlers:
                h.close()
        for h in before_handlers:
            root_logger.addHandler(h)
        logbook._FILE_HANDLER = None
        logbook.LOG_FILE = None


def test_random_interleavings_of_saves_swaps_and_ticks_only_prune_by_current_root(tmp_path: Path, monkeypatch):
    """Generative invariant test: random sequences of saves on A/B (0, 50, corrupt), swaps A<->B,
    stale refresh signals, and ticks. Archives may only be removed according to the CURRENT active
    data_root's positively known limit — never 0 or unknown."""
    import random
    from types import SimpleNamespace
    from backend import app_settings
    from backend.routers import settings_api

    rng = random.Random(20261217)
    root_a = tmp_path / "root_a"
    root_b = tmp_path / "root_b"
    log_dir = tmp_path / "logs"
    root_a.mkdir()
    root_b.mkdir()
    log_dir.mkdir()
    (root_a / app_settings.SETTINGS_FILENAME).write_text(
        json.dumps({"storage": {"server_log_max_mb": 0}}), encoding="utf-8",
    )
    (root_b / app_settings.SETTINGS_FILENAME).write_text(
        json.dumps({"storage": {"server_log_max_mb": 0}}), encoding="utf-8",
    )
    log_file = log_dir / "sp.log"

    root_logger = logging.getLogger()
    before_handlers = list(root_logger.handlers)
    monkeypatch.setenv("SP_LOG_DIR", str(log_dir))
    for h in list(root_logger.handlers):
        root_logger.removeHandler(h)
    logbook._FILE_HANDLER = None
    logbook.LOG_FILE = None
    logbook.install(file=True)
    fh = logbook._FILE_HANDLER
    assert fh is not None
    # Stop the background keeper so each step asserts exact deterministic tick outcomes.
    fh._stopped = True
    try:
        app = create_app(data_root=root_a, watch=False)
        with TestClient(app):
            req = SimpleNamespace(app=app)
            store_by_root = {root_a: app.state.store}
            app.state.swap_data_root(root_b)
            store_by_root[root_b] = app.state.store
            app.state.swap_data_root(root_a)
            store_by_root[root_a] = app.state.store
            state_by_root: dict[Path, str] = {root_a: "0", root_b: "0"}
            active = root_a

            def write_mode(target: Path, mode: str) -> None:
                settings_file = target / app_settings.SETTINGS_FILENAME
                if mode == "absent":
                    settings_file.unlink(missing_ok=True)
                    app.state.refresh_log_retention()
                elif mode == "corrupt":
                    settings_file.write_text("{corrupt", encoding="utf-8")
                    app.state.refresh_log_retention()
                else:
                    if state_by_root[target] == "corrupt":
                        settings_file.unlink(missing_ok=True)
                    settings_api.update_settings(
                        req,
                        {"values": {app_settings.SERVER_LOG_MAX_MB: int(mode)}},
                        store_by_root[target],
                    )
                state_by_root[target] = mode

            for step in range(40):
                op = rng.choice(["save_a", "save_b", "swap_a", "swap_b", "refresh", "tick"])
                if op == "save_a":
                    write_mode(root_a, rng.choice(["0", "50", "absent", "corrupt"]))
                elif op == "save_b":
                    write_mode(root_b, rng.choice(["0", "50", "absent", "corrupt"]))
                elif op == "swap_a":
                    app.state.swap_data_root(root_a)
                    store_by_root[root_a] = app.state.store
                    active = root_a
                elif op == "swap_b":
                    app.state.swap_data_root(root_b)
                    store_by_root[root_b] = app.state.store
                    active = root_b
                elif op == "refresh":
                    app.state.refresh_log_retention()
                # Always ensure 12 x 5 MB = 60 MB compressed archives before ticking.
                for day in range(1, 13):
                    archive = log_file.with_name(f"sp-202612{day:02d}T000000.000000Z-1-0.log.gz")
                    if not archive.exists():
                        _packed_of_size(log_file, day, 5)
                expected_mode = state_by_root[active]
                expected_limits = {"0": (0, 0), "50": (0, 50), "absent": (0, 50), "corrupt": None}[expected_mode]
                expected_pruned = 2 if expected_mode in ("50", "absent") else 0
                pruned = fh.tick()["pruned"]
                assert pruned == expected_pruned, (
                    f"step={step} op={op} active={active.name} mode={expected_mode}: pruned={pruned} != {expected_pruned}"
                )
                assert logbook.retention() == expected_limits
    finally:
        for h in list(root_logger.handlers):
            root_logger.removeHandler(h)
            if h not in before_handlers:
                h.close()
        for h in before_handlers:
            root_logger.addHandler(h)
        logbook._FILE_HANDLER = None
        logbook.LOG_FILE = None


def test_the_logs_limit_reaches_it_one_way_only():
    """Only server.py (serialized under data_root_swap_lock) may call configure_retention(),
    and every call passes either ``app_settings.server_log_limit_source(...)`` or ``None``.
    ``refresh_retention()`` takes no path or source argument by signature."""
    import inspect
    import re

    assert inspect.signature(logbook.refresh_retention).parameters == {}
    package = Path(logbook.__file__).parent
    calls = []
    for file in sorted(package.rglob("*.py")):
        for found in re.finditer(r"configure_retention\((.*)", file.read_text(encoding="utf-8")):
            if file.name != "logbook.py":
                calls.append((file.name, found.group(1).strip()))
    assert {name for name, _ in calls} == {"server.py"}, calls
    source_calls = [c for c in calls if c[1].startswith("app_settings.server_log_limit_source(")]
    forget_calls = [c for c in calls if c[1].startswith("None")]
    assert len(source_calls) >= 3 and len(forget_calls) >= 2
    assert len(source_calls) + len(forget_calls) == len(calls), calls
    setters = [
        file.name
        for file in package.rglob("*.py")
        if re.search(
            r"\.set_retention\(|\.forget_retention\(|\.set_retention_source\(|\.set_retention_state\(",
            file.read_text(encoding="utf-8"),
        )
    ]
    assert setters == ["logbook.py"]


def test_an_archive_that_cannot_be_removed_stops_the_pass_and_no_newer_one_goes_first(tmp_path: Path, monkeypatch):
    """Sixty megabytes, the limit fifty, the oldest archive held (Windows: open in another program):
    the pass removes nothing — not the second oldest in its place — and the next pass, the file
    free again, removes the two oldest."""
    path = tmp_path / "sp.log"
    files = [_packed_of_size(path, day, 5) for day in range(1, 13)]
    asked, real = [], Path.unlink

    def held(self, *args, **kwargs):
        asked.append(self.name)
        if self == files[0]:
            raise PermissionError(13, "The process cannot access the file because it is being used", str(self))
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", held)
    assert logbook.keep_archives(path, max_mb=50)["pruned"] == 0
    assert asked == [files[0].name] and all(file.exists() for file in files)
    monkeypatch.undo()
    assert logbook.keep_archives(path, max_mb=50)["pruned"] == 2 and [file.exists() for file in files[:3]] == [False, False, True]


def test_what_the_limit_counts_is_the_compressed_archives_alone(tmp_path: Path):
    """The Monitor's two numbers: every kept file, and the part the limit counts — not a file cut
    and not yet compressed, not a compressed one whose plain file is still there, not the old rotation's."""
    path = tmp_path / "sp.log"
    path.write_text("now\n")
    path.with_name("sp.log.1").write_text("old\n" * 100)
    _packed_of_size(path, 1, 2), _packed_of_size(path, 2, 3)
    pair = _packed_of_size(path, 3, 4)
    pair.with_name(pair.name[:-3]).write_text("cut, the two not yet compared\n")
    path.with_name("sp-20261204T000000.000000Z-1-0.log").write_text("cut, not yet compressed\n")
    assert logbook.archives_counted(path) == (2, 5 * 1024 * 1024)
    assert len([file for file in logbook.log_files(path) if file != path]) > 2


@pytest.mark.parametrize("megabytes", [0.5, 60, 600])
def test_the_size_limit_never_takes_the_newest_archive(tmp_path: Path, megabytes):
    """A limit smaller than one archive, or one archive larger than the default: the last of the history stays."""
    path = tmp_path / "sp.log"
    older, newest = _packed_of_size(path, 1, megabytes), _packed_of_size(path, 2, megabytes)
    limit = {"max_mb": 1 if megabytes < 1 else 50}
    assert logbook.keep_archives(path, **limit)["pruned"] == (0 if megabytes < 1 else 1)
    assert newest.exists() and older.exists() == (megabytes < 1)
    (tmp_path / "other").mkdir()
    alone = _packed_of_size(tmp_path / "other" / "sp.log", 1, megabytes)
    assert logbook.keep_archives(alone.with_name("sp.log"), max_mb=1)["pruned"] == 0 and alone.exists()


def test_the_first_pass_after_an_upgrade_removes_nothing_and_the_old_rotation_is_still_read(tmp_path: Path):
    """A folder as the version before left it — sp.log and sp.log.1 … 3, no archive: the default limit
    finds nothing to remove; the three files stay, are read in order with the live one, and are not
    counted when archives later pass the limit."""
    from backend.hookshared import server_log_lines

    path = tmp_path / "sp.log"
    path.write_text("now\n")
    for number in (1, 2, 3):
        path.with_name(f"sp.log.{number}").write_text(f"old {number}\n" + "x" * 1024 + "\n")
    before = {file.name: file.read_bytes() for file in tmp_path.iterdir()}
    assert logbook.keep_archives(path, max_mb=50)["pruned"] == 0
    assert {file.name: file.read_bytes() for file in tmp_path.iterdir() if file.name in before} == before
    said = [line for file in logbook.log_files(path) for line in server_log_lines(file) if not line.startswith("x")]
    assert said == ["old 3", "old 2", "old 1", "now"]
    packed = [_packed_of_size(path, day, 5) for day in range(1, 13)]
    assert logbook.keep_archives(path, max_mb=50)["pruned"] == 2 and [file.exists() for file in packed[:3]] == [False, False, True]
    assert {name: (tmp_path / name).read_bytes() for name in before} == before


def _archive(path: Path, stamp: str, text: str, *, packed: bool = False) -> Path:
    import gzip

    target = path.with_name(f"sp-{stamp}-1-1.log" + (".gz" if packed else ""))
    target.write_bytes(gzip.compress(text.encode(), mtime=0) if packed else text.encode())
    return target


def test_what_a_killed_pass_left_is_finished_by_the_next(tmp_path: Path):
    path = tmp_path / "sp.log"
    path.write_text("live\n")
    left_tmp = path.with_name("sp-20261201T000000.000000Z-1-1.log.gz.tmp")
    left_tmp.write_bytes(b"half a gzip")
    _archive(path, "20261201T000000.000000Z", "one\n")                         # cut, not compressed
    _archive(path, "20261202T000000.000000Z", "two\n")                         # compressed and published,
    _archive(path, "20261202T000000.000000Z", "two\n", packed=True)            # … the plain one not yet removed
    damaged = _archive(path, "20261203T000000.000000Z", "three\nfour\n")       # a pair that does not agree:
    _archive(path, "20261203T000000.000000Z", "three\n", packed=True)          # nothing of it is removed
    done = logbook.keep_archives(path)
    assert done == {"compressed": 2, "waiting": 0, "pruned": 0, "busy": 0, "differ": 1}
    names = sorted(entry.name for entry in tmp_path.iterdir() if entry.name != "sp.log.lock")
    assert names == ["sp-20261201T000000.000000Z-1-1.log.gz", "sp-20261202T000000.000000Z-1-1.log.gz",
                     "sp-20261203T000000.000000Z-1-1.log", "sp-20261203T000000.000000Z-1-1.log.gz", "sp.log"]
    from backend.hookshared import server_log_lines
    files = logbook.log_files(path)
    assert files[2] == damaged                                                 # readers take the whole one
    assert [line for file in files for line in server_log_lines(file)] == ["one", "two", "three", "four", "live"]


def test_archives_are_kept_until_the_operator_sets_a_limit(tmp_path: Path):
    path = tmp_path / "sp.log"
    path.write_text("live\n")
    stamps = ["20250101T000000.000000Z", "20261201T000000.000000Z", "20261210T000000.000000Z", "20261213T000000.000000Z"]
    for stamp in stamps:
        _archive(path, stamp, "x" * 300_000 + stamp + "\n", packed=True)
    plain = _archive(path, "20200101T000000.000000Z", "old and still held\n")
    now = 1797206400.0     # 14 Dec 2026, 00:00 UTC
    kept = lambda: sorted(e.name[3:11] for e in tmp_path.iterdir() if e.name.endswith(".gz"))   # noqa: E731

    assert logbook.keep_archives(path, now=now)["pruned"] == 0
    # No limit by default, whatever the age: only what was cut gets compressed.
    assert kept() == ["20200101", "20250101", "20261201", "20261210", "20261213"] and not plain.exists()
    assert logbook.keep_archives(path, max_days=30, now=now)["pruned"] == 2
    assert kept() == ["20261201", "20261210", "20261213"]
    size = (tmp_path / "sp-20261213T000000.000000Z-1-1.log.gz").stat().st_size
    assert size < 1024 * 1024
    assert logbook.keep_archives(path, max_mb=1, now=now)["pruned"] == 0          # under a megabyte in all: kept
    assert logbook.keep_archives(path, max_days=3, max_mb=1, now=now)["pruned"] == 2
    assert kept() == ["20261213"] and path.read_text() == "live\n"


def test_every_reader_gets_the_old_rotation_the_archives_and_the_live_file(tmp_path: Path):
    from backend import diagnostics
    from backend.hookshared import server_log_files

    path = tmp_path / "sp.log"
    now = 1797206400.0
    row = lambda ts, msg: json.dumps({"ts": ts, "level": "WARNING", "logger": "t", "msg": msg}) + "\n"   # noqa: E731
    (tmp_path / "sp.log.2").write_text(row(now - 500, "from the old rotation, older"))
    (tmp_path / "sp.log.1").write_text(row(now - 400, "from the old rotation"))
    _archive(path, "20261213T230000.000000Z", row(now - 300, "from a compressed archive"), packed=True)
    _archive(path, "20261213T233000.000000Z", row(now - 200, "from a cut file"))
    path.write_text(row(now - 100, "from the live file"))
    (tmp_path / "sp.log.lock").write_text("")
    (tmp_path / "sp-other.log").write_text("not an archive\n")
    names = [f.name for f in server_log_files(path)]
    assert names == ["sp.log.2", "sp.log.1", "sp-20261213T230000.000000Z-1-1.log.gz",
                     "sp-20261213T233000.000000Z-1-1.log", "sp.log"]
    assert logbook.log_files is server_log_files
    report = "\n".join(diagnostics.server_log(path, now))
    for said in ("older", "from the old rotation", "from a compressed archive", "from a cut file", "from the live file"):
        assert said in report, said
    assert report.index("from a compressed archive") < report.index("from a cut file") < report.index("from the live file")


def test_the_server_writes_through_the_archiving_file(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SP_LOG_DIR", str(tmp_path))
    root = logging.getLogger()
    before = list(root.handlers)
    for handler in before:
        root.removeHandler(handler)
    try:
        logbook.install()
        ours = [h for h in root.handlers if isinstance(h, logbook.ArchivingFileHandler)]
        assert len(ours) == 1 and ours[0].path == tmp_path / "sp.log"
        # Until the settings are read the handler removes nothing; what will be in force is the default.
        assert (ours[0].max_days, ours[0].max_mb, ours[0].limits_known) == (0, 0, False)
        assert logbook.retention() is None
        logbook.configure_retention((7, 50))
        assert (ours[0].max_days, ours[0].max_mb, ours[0].limits_known) == (7, 50, True) and logbook.retention() == (7, 50)
        logbook.configure_retention(None)   # the settings could not be read: known no more
        assert (ours[0].max_days, ours[0].max_mb, ours[0].limits_known) == (0, 0, False) and logbook.retention() is None
        logging.getLogger("test.install").info("one line")
        assert '"msg": "one line"' in (tmp_path / "sp.log").read_text()
    finally:
        for handler in list(root.handlers):
            if handler not in before:
                root.removeHandler(handler)
                handler.close()
        for handler in before:
            root.addHandler(handler)
        logbook._FILE_HANDLER = None
        logbook.LOG_FILE = None


def test_relative_sp_log_dir_resolves_to_full_folder_in_json_and_text(tmp_path: Path, monkeypatch):
    """A relative SP_LOG_DIR resolves to the full absolute folder at install
    time (staying absolute even after cwd changes) and appears with its source in both
    GET /api/logs and GET /api/logs/text."""
    work = tmp_path / "work"
    other = tmp_path / "other"
    data = tmp_path / "data"
    work.mkdir()
    other.mkdir()
    data.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.setenv("SP_LOG_DIR", "relative-logs")
    root_logger = logging.getLogger()
    before = list(root_logger.handlers)
    for h in before:
        root_logger.removeHandler(h)
    prev_handler, prev_file, prev_src = logbook._FILE_HANDLER, logbook.LOG_FILE, logbook.LOG_ROOT_SOURCE
    logbook._FILE_HANDLER = None
    logbook.LOG_FILE = None
    logbook.LOG_ROOT_SOURCE = ""
    try:
        logbook.install()
        expected = (work / "relative-logs").resolve()
        # Move cwd elsewhere after install to prove the resolved folder sticks.
        monkeypatch.chdir(other)
        app = create_app(data_root=data, watch=False, run_monitor=False)
        with TestClient(app) as client:
            payload = client.get("/api/logs").json()["summary"]
            assert payload["log_root"] == str(expected)
            assert payload["log_root_source"] == "SP_LOG_DIR"
            plain = client.get("/api/logs/text").text
            assert f"log folder: {expected} (SP_LOG_DIR)" in plain
    finally:
        for h in list(root_logger.handlers):
            if h not in before:
                root_logger.removeHandler(h)
                h.close()
        for h in before:
            root_logger.addHandler(h)
        logbook._FILE_HANDLER = prev_handler
        logbook.LOG_FILE = prev_file
        logbook.LOG_ROOT_SOURCE = prev_src


def test_symlink_loop_in_sp_log_dir_and_sp_log_never_crashes_install_or_api(tmp_path: Path, monkeypatch):
    """A self-loop symlink in SP_LOG_DIR falls back cleanly to
    memory/stdout (never RuntimeError), and replacing sp.log with a self-loop after startup
    still answers 200 on GET /api/logs and GET /api/logs/text."""
    loop = tmp_path / "loop_logs"
    try:
        loop.symlink_to(loop)
    except OSError:
        pytest.skip("a symlink needs privileges on Windows")

    data = tmp_path / "data"
    data.mkdir()
    root_logger = logging.getLogger()
    before = list(root_logger.handlers)
    for h in before:
        root_logger.removeHandler(h)
    prev_handler, prev_file, prev_src = logbook._FILE_HANDLER, logbook.LOG_FILE, logbook.LOG_ROOT_SOURCE
    logbook._FILE_HANDLER = None
    logbook.LOG_FILE = None
    logbook.LOG_ROOT_SOURCE = ""
    try:
        # 1. Self-loop SP_LOG_DIR at install time -> clean fallback to memory+stdout.
        monkeypatch.setenv("SP_LOG_DIR", str(loop))
        logbook.install(file=True)
        assert logbook.active_log_file() is None
        assert logbook.active_log_place() == (None, "")

        # 1b. An unresolvable traversal (loop/../other) must NOT lexically collapse into other/,
        # even if the OS mkdir lexically normalizes '..' before hitting the filesystem (Windows).
        for h in list(root_logger.handlers):
            root_logger.removeHandler(h)
            if h not in before:
                h.close()
        other = tmp_path / "other"
        other.mkdir()
        monkeypatch.setenv("SP_LOG_DIR", str(loop / ".." / "other"))
        logbook.install(file=True)
        assert logbook.active_log_file() is None
        assert logbook.active_log_place() == (None, "")
        assert not any(isinstance(h, logbook.ArchivingFileHandler) for h in root_logger.handlers)
        assert list(other.iterdir()) == []

        # 1c. A regular file crossed by '..' (file/../other) is also rejected without touching other/.
        for h in list(root_logger.handlers):
            root_logger.removeHandler(h)
            if h not in before:
                h.close()
        blocker = tmp_path / "not_a_dir"
        blocker.write_text("x", encoding="utf-8")
        monkeypatch.setenv("SP_LOG_DIR", str(blocker / ".." / "other"))
        logbook.install(file=True)
        assert logbook.active_log_file() is None
        assert logbook.active_log_place() == (None, "")
        assert list(other.iterdir()) == []

        # Reset all handlers (including RING which may already be in `before`) for part 2.
        for h in list(root_logger.handlers):
            root_logger.removeHandler(h)
            if h not in before:
                h.close()
        logbook._FILE_HANDLER = None
        logbook.LOG_FILE = None
        logbook.LOG_ROOT_SOURCE = ""

        real_dir = tmp_path / "real_logs"
        monkeypatch.setenv("SP_LOG_DIR", str(real_dir))
        logbook.install(file=True)
        sp_log = real_dir / "sp.log"
        sp_log.unlink(missing_ok=True)
        sp_log.symlink_to(sp_log)

        app = create_app(data_root=data, watch=False, run_monitor=False)
        with TestClient(app) as client:
            r_json = client.get("/api/logs")
            r_text = client.get("/api/logs/text")
            assert r_json.status_code == 200
            assert r_text.status_code == 200
            assert r_json.json()["summary"]["log_root"] == str(real_dir.resolve())
            assert f"log folder: {real_dir.resolve()} (SP_LOG_DIR)" in r_text.text
    finally:
        for h in list(root_logger.handlers):
            if h not in before:
                root_logger.removeHandler(h)
                h.close()
        for h in before:
            root_logger.addHandler(h)
        logbook._FILE_HANDLER = prev_handler
        logbook.LOG_FILE = prev_file
        logbook.LOG_ROOT_SOURCE = prev_src


def test_symlinked_sp_log_file_reports_handler_archive_folder_not_file_target(tmp_path: Path, monkeypatch):
    """When logs/sp.log is a symlink to other/live, rotation and
    archives live in logs/, so GET /api/logs and /api/logs/text report logs/ (live.parent), not other/."""
    logs = tmp_path / "logs"
    other = tmp_path / "other"
    data = tmp_path / "data"
    logs.mkdir()
    other.mkdir()
    data.mkdir()
    target = other / "live"
    target.write_text("", encoding="utf-8")
    try:
        (logs / "sp.log").symlink_to(target)
    except OSError:
        pytest.skip("a symlink needs privileges on Windows")
    (logs / "sp.log.1").write_text("archived\n", encoding="utf-8")

    monkeypatch.setenv("SP_LOG_DIR", str(logs))
    root_logger = logging.getLogger()
    before = list(root_logger.handlers)
    for h in before:
        root_logger.removeHandler(h)
    prev_handler, prev_file, prev_src = logbook._FILE_HANDLER, logbook.LOG_FILE, logbook.LOG_ROOT_SOURCE
    logbook._FILE_HANDLER = None
    logbook.LOG_FILE = None
    logbook.LOG_ROOT_SOURCE = ""
    try:
        logbook.install(file=True)
        app = create_app(data_root=data, watch=False, run_monitor=False)
        with TestClient(app) as client:
            summary = client.get("/api/logs").json()["summary"]
            assert summary["log_root"] == str(logs.resolve())
            assert summary["log_root_source"] == "SP_LOG_DIR"
            assert summary["log_archives"] == 1
            plain = client.get("/api/logs/text").text
            assert f"log folder: {logs.resolve()} (SP_LOG_DIR)" in plain
    finally:
        for h in list(root_logger.handlers):
            if h not in before:
                root_logger.removeHandler(h)
                h.close()
        for h in before:
            root_logger.addHandler(h)
        logbook._FILE_HANDLER = prev_handler
        logbook.LOG_FILE = prev_file
        logbook.LOG_ROOT_SOURCE = prev_src


def _write_sized_gzip(path: Path, target_bytes: int, seed: int) -> Path:
    """Create a valid ``.gz`` file whose compressed size on disk is close to ``target_bytes``."""
    import gzip
    import hashlib

    raw = bytearray()
    block = 0
    while len(raw) < target_bytes:
        raw.extend(hashlib.sha256(f"{seed}-{block}".encode()).digest())
        block += 1
    path.write_bytes(gzip.compress(bytes(raw[:target_bytes]), compresslevel=1, mtime=0))
    return path


def test_same_timestamp_archives_keep_numeric_sequence_order_for_readers(tmp_path: Path, monkeypatch):
    """Archives cut within the same UTC timestamp must be read in numeric
    sequence order (``-9`` before ``-10``, ``-99`` before ``-100``), not
    lexicographically — for plain, compressed, hyphenated stems, and live cuts."""
    import gzip
    from datetime import datetime, timezone

    from backend.hookshared import server_log_archive_key, server_log_files, server_log_lines

    stamp = "20261218T100000.123456Z"
    seqs = [1, 2, 9, 10, 11, 99, 100]

    # 0. Key helper handles hyphenated stems, suffixless logs, numeric pid/seq, and rejects non-archives.
    assert server_log_archive_key(Path("sp.log"), f"sp-{stamp}-9-10.log") == (stamp, 9, 10)
    assert server_log_archive_key(Path("sp.log"), f"sp-{stamp}-10-2.log.gz") == (stamp, 10, 2)
    assert server_log_archive_key(Path("sp.log"), f"sp-{stamp}-9-10.log") < server_log_archive_key(
        Path("sp.log"), f"sp-{stamp}-10-2.log.gz"
    )
    assert server_log_archive_key(Path("splog"), f"splog-{stamp}-42-100") == (stamp, 42, 100)
    assert server_log_archive_key(Path("sp.log"), "sp-other.log") is None
    assert server_log_archive_key(Path("sp.log"), "sp.log") is None

    # 1. Mixed plain + compressed archives sharing one timestamp and pid.
    path = tmp_path / "mixed" / "my-sp.log"
    path.parent.mkdir()
    for seq in seqs:
        compressed = seq % 2 == 0
        name = f"my-sp-{stamp}-42-{seq}.log" + (".gz" if compressed else "")
        body = f"seq {seq}\n".encode()
        (path.parent / name).write_bytes(gzip.compress(body, mtime=0) if compressed else body)
    path.write_text("live\n", encoding="utf-8")

    files = server_log_files(path)
    assert logbook.log_files(path) == files
    assert [f.name for f in files[:-1]] == [
        f"my-sp-{stamp}-42-{seq}.log" + (".gz" if seq % 2 == 0 else "") for seq in seqs
    ]
    assert [line for f in files for line in server_log_lines(f)] == [f"seq {seq}" for seq in seqs] + ["live"]

    # 2. Deterministic frozen-clock reproduction of rapid cuts crossing 9 -> 10 on any OS.
    live = tmp_path / "frozen" / "sp.log"
    live.parent.mkdir()
    frozen_dt = datetime(2026, 12, 18, 10, 0, 0, 123456, tzinfo=timezone.utc)

    class _FrozenDateTime:
        @staticmethod
        def now(tz=None):
            return frozen_dt if tz is not None else frozen_dt.replace(tzinfo=None)

        @staticmethod
        def strptime(value: str, fmt: str):
            return datetime.strptime(value, fmt)

    monkeypatch.setattr(logbook, "datetime", _FrozenDateTime)
    monkeypatch.setattr(logbook, "_archive_seq", 0)
    mine, other = _two_on_one_file(live)
    busy, said = [False], [1]

    def neighbour_writes(name: str) -> None:
        if name == "opened" and not busy[0]:
            busy[0] = True
            try:
                _say(other, f"n {said[0]} ")
                said[0] += 1
            finally:
                busy[0] = False

    try:
        _say(other, "n 0 ")
        monkeypatch.setattr(logbook, "_stage", neighbour_writes)
        for number in range(3):
            _say(mine, f"m {number} ")
        monkeypatch.setattr(logbook, "_stage", lambda name: None)
        assert logbook.keep_archives(live)["waiting"] == 1
        _say(mine, "m 3 ")
        assert _lines_of(live, [0]) == {"m": [0, 1, 2, 3], "n": list(range(said[0]))}
        logbook.keep_archives(live)
        assert _lines_of(live, [0]) == {"m": [0, 1, 2, 3], "n": list(range(said[0]))}
    finally:
        mine.close()
        other.close()


def test_prune_with_same_timestamp_orders_by_sequence_not_size_and_keeps_newest(tmp_path: Path):
    """When compressed archives share the same UTC timestamp, pruning removes
    strictly oldest-first by ``(stamp, pid, seq)`` — never by file size and
    never lexicographically — and the newest archive always stays."""
    stamp = "20261218T100000.123456Z"

    # Case A: different compressed sizes at the same timestamp; newer seq=10 is smaller
    # than older seq=8 and seq=9 and sorts earlier lexicographically ("-10" < "-9").
    dir_a = tmp_path / "size_order"
    dir_a.mkdir()
    live_a = dir_a / "sp.log"
    live_a.write_text("live\n", encoding="utf-8")
    a8 = _write_sized_gzip(dir_a / f"sp-{stamp}-7-8.log.gz", 500_000, seed=8)
    a9 = _write_sized_gzip(dir_a / f"sp-{stamp}-7-9.log.gz", 600_000, seed=9)
    a10 = _write_sized_gzip(dir_a / f"sp-{stamp}-7-10.log.gz", 300_000, seed=10)
    assert a10.stat().st_size < a8.stat().st_size < a9.stat().st_size
    assert a8.stat().st_size + a9.stat().st_size + a10.stat().st_size > 1024 * 1024
    assert a9.stat().st_size + a10.stat().st_size <= 1024 * 1024

    done_a = logbook.keep_archives(live_a, max_mb=1)
    assert done_a["pruned"] == 1
    assert not a8.exists(), "oldest archive (seq=8) must be pruned first"
    assert a9.exists() and a10.exists(), "newer archives (seq=9, seq=10) must remain"

    # Case B: newest archive always stays even when cap is smaller than one archive,
    # newer seq=10 is smaller than older seq=9, and both share the exact same timestamp.
    dir_b = tmp_path / "newest_stays_smaller"
    dir_b.mkdir()
    live_b = dir_b / "sp.log"
    live_b.write_text("live\n", encoding="utf-8")
    b9 = _write_sized_gzip(dir_b / f"sp-{stamp}-7-9.log.gz", 1_300_000, seed=19)
    b10 = _write_sized_gzip(dir_b / f"sp-{stamp}-7-10.log.gz", 1_200_000, seed=20)
    assert b10.stat().st_size < b9.stat().st_size
    assert b10.stat().st_size > 1024 * 1024

    done_b = logbook.keep_archives(live_b, max_mb=1)
    assert done_b["pruned"] == 1
    assert not b9.exists(), "older archive (seq=9) must be pruned"
    assert b10.exists(), "newest archive (seq=10) must always stay"

    # Case C: equal compressed sizes at the same timestamp across digit boundary 9 -> 10.
    dir_c = tmp_path / "newest_stays_equal"
    dir_c.mkdir()
    live_c = dir_c / "sp.log"
    live_c.write_text("live\n", encoding="utf-8")
    c9 = _write_sized_gzip(dir_c / f"sp-{stamp}-7-9.log.gz", 1_200_000, seed=30)
    c10 = dir_c / f"sp-{stamp}-7-10.log.gz"
    c10.write_bytes(c9.read_bytes())
    assert c9.stat().st_size == c10.stat().st_size > 1024 * 1024

    done_c = logbook.keep_archives(live_c, max_mb=1)
    assert done_c["pruned"] == 1
    assert not c9.exists(), "older archive (seq=9) must be pruned before seq=10"
    assert c10.exists(), "newest archive (seq=10) must always stay"
