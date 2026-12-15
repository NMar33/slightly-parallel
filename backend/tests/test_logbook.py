"""The log is small, sums itself up, and comes out as text an AI can read."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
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


# ---------------------------------------------------------------------------
# The file: no line is lost when it is cut, compressed and kept (tk_7f5df45d)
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


@pytest.mark.parametrize("at", ["checked", "cut", "compressed"])
def test_a_stopped_neighbour_holding_a_lock_does_not_stop_the_log(tmp_path: Path, at: str):
    """One process stops for good while it holds its file, the maintenance
    lock, or an archive it is compressing. The others write every line and
    end; nothing waits for it. (No clock is read: they finish, or the test's
    own limit ends it.)"""
    path = tmp_path / "sp.log"
    stopped = _writer(path, "z", 5000, at=at, then="stop", hit=2, maintain=True)
    flag = Path(str(path) + ".z.stopped")
    for _ in range(600):
        if flag.exists() or stopped.poll() is not None:
            break
        threading.Event().wait(0.05)
    assert flag.exists(), "the neighbour never reached the step"
    try:
        others = [_writer(path, letter, 1500, maintain=True) for letter in "abc"]
        ended = [_end(w, 120) for w in others]
        assert [code for code, _ in ended] == [0, 0, 0], ended
        found = _lines_of(path)                                 # read while the neighbour is still stopped
        assert all(sorted(found[f"{letter}.0"]) == list(range(1500)) for letter in "abc")
    finally:
        stopped.kill()
        _end(stopped, 30)
    _settle(path)
    found = _lines_of(path)
    assert all(sorted(found[f"{letter}.0"]) == list(range(1500)) for letter in "abc")
    assert found["z.0"] == list(range(len(found["z.0"])))
    _nothing_left_behind(path)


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


def test_by_default_every_archive_is_kept_and_a_limit_of_fifty_megabytes_takes_the_oldest_first(tmp_path: Path):
    """No default removes anything: the default limits are 0 and 0, and a pass that is given no
    limit removes nothing. With a limit the operator set, 50 MB: twelve archives of five megabytes
    are sixty, the two oldest go, the rest — fifty in all — stay, the newest among them."""
    assert (logbook.DEFAULT_ARCHIVE_DAYS, logbook.DEFAULT_ARCHIVE_MAX_MB) == (0, 0)
    from datetime import datetime, timezone

    path = tmp_path / "sp.log"
    path.write_text("live\n")
    files = [_packed_of_size(path, day, 5) for day in range(1, 13)]
    long_after = datetime(2030, 1, 1, tzinfo=timezone.utc).timestamp()
    assert logbook.keep_archives(path, now=long_after)["pruned"] == 0 and all(file.exists() for file in files)
    assert logbook.keep_archives(path, max_mb=50, now=long_after)["pruned"] == 2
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


#: What the settings file holds for the two limits: the megabytes stored, or nothing stored.
STORED = {"0": {"storage": {"server_log_max_mb": 0}}, "100": {"storage": {"server_log_max_mb": 100}},
          "20": {"storage": {"server_log_max_mb": 20, "server_log_days": 0}}, "no key": {"terminal": {}}, "empty": {}}
#: The state of the file when the server reads it → are the limits known. Each "not known" way
#: is one that made ``app_settings.load`` answer with defaults.
FILE_STATES = {
    "read whole": True, "no file": True,
    "no data folder": False, "the data folder a file": False,
    "cannot be opened": False, "cut short": False, "not an object": False, "empty file": False,
    "the section a list": False, "megabytes a word": False, "megabytes negative": False, "megabytes true": False,
    "days a word": False, "megabytes past the maximum": False,
}


def _settings_in_state(root: Path, stored: dict, state: str, monkeypatch) -> None:
    from backend import app_settings

    file = root / app_settings.SETTINGS_FILENAME
    text = json.dumps(stored)
    bad = {"megabytes a word": {"server_log_max_mb": "fifty"}, "megabytes negative": {"server_log_max_mb": -1},
           "megabytes true": {"server_log_max_mb": True}, "days a word": {"server_log_days": "week"},
           "megabytes past the maximum": {"server_log_max_mb": 10**9}}
    if state == "no file":
        return
    if state == "no data folder":       # a drive that is not mounted is not a new install
        root.rmdir()
        return
    if state == "the data folder a file":
        root.rmdir()
        root.write_text("", encoding="utf-8")
        return
    if state == "cut short":
        text = text[: max(1, len(text) // 2)] if len(text) > 2 else "{"
    elif state == "not an object":
        text = json.dumps([stored])
    elif state == "empty file":
        text = ""
    elif state == "the section a list":
        text = json.dumps({**stored, "storage": []})
    elif state in bad:
        text = json.dumps({**stored, "storage": {**stored.get("storage", {}), **bad[state]}})
    file.write_text(text, encoding="utf-8")
    if state == "cannot be opened":
        def refused(path, *args, **kwargs):
            raise PermissionError(13, "Permission denied", str(path))
        monkeypatch.setattr(app_settings, "safe_read_json", refused)


@pytest.mark.parametrize("state", FILE_STATES)
@pytest.mark.parametrize("stored", STORED)
def test_an_archive_is_removed_only_when_the_limit_is_positively_known(tmp_path: Path, monkeypatch, stored, state):
    """Stored value × the state of the settings file. The limit is known when the file is read
    whole (a key that is absent is its default) or there is no file; in every other state nothing
    is removed, whatever is stored — and what is removed when known is by the stored value alone."""
    from backend import app_settings

    root = tmp_path / "data"
    root.mkdir()
    _settings_in_state(root, STORED[stored], state, monkeypatch)
    limits = app_settings.server_log_limits(root)
    megabytes = 0 if state == "no file" else STORED[stored].get("storage", {}).get("server_log_max_mb", 0)
    set_by_the_operator = megabytes > 0
    assert limits == ((0, megabytes) if FILE_STATES[state] else None)
    # ``load`` still answers the page with something in every state: it is not what the log goes by.
    if root.is_dir():
        assert app_settings.SERVER_LOG_MAX_MB in app_settings.load(root)

    path = tmp_path / "log" / "sp.log"
    path.parent.mkdir()
    files = [_packed_of_size(path, day, 5) for day in range(1, 13)]
    mine = logbook.ArchivingFileHandler(path)
    asked, real = [], Path.unlink
    monkeypatch.setattr(Path, "unlink", lambda self, *a, **kw: (asked.append(self.name), real(self, *a, **kw))[1])
    try:
        mine.set_retention(max_days=0, max_mb=50)          # known before, by an earlier read
        if limits is None:
            mine.forget_retention()
        else:
            mine.set_retention(max_days=limits[0], max_mb=limits[1])
        mine.tick()
    finally:
        mine.close()
    gone = {0: 0, 100: 0, 50: 2, 20: 8}[megabytes] if FILE_STATES[state] else 0
    if not set_by_the_operator or not FILE_STATES[state]:
        assert asked == []      # without a limit the operator set and the server read: not one removal asked
    assert len(asked) == gone and [file.exists() for file in files] == [False] * gone + [True] * (12 - gone)


def test_the_logs_limit_reaches_it_one_way_only():
    """Start, a change of the data folder and a save of the settings all go through
    ``app_settings.server_log_limits``: no caller builds the limit from ``load``'s values."""
    import re

    package = Path(logbook.__file__).parent
    calls = []
    for file in sorted(package.rglob("*.py")):
        for found in re.finditer(r"configure_retention\((.*)", file.read_text(encoding="utf-8")):
            if file.name != "logbook.py":
                calls.append((file.name, found.group(1).strip()))
    assert len(calls) == 3 and {name for name, _ in calls} == {"server.py", "settings_api.py"}
    assert all(argument.startswith("app_settings.server_log_limits(") for _, argument in calls), calls
    setters = [file.name for file in package.rglob("*.py") if re.search(r"\.set_retention\(|\.forget_retention\(", file.read_text(encoding="utf-8"))]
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
