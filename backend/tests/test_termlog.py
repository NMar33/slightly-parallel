"""The terminal log (termlog.py, routers/termlog.py): a page's
batch is kept per mode, refused whole when it is wrong, bounded; Full turns
itself back to Light; old files go; the day reads back for the Monitor; the
report holds no text anyone typed."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import app_settings, file_safety, route_table, termlog, ultralog
from backend.server import create_app

SECRET = "hunter2-s3cr3t-paste"


@pytest.fixture()
def root(tmp_path: Path) -> Path:
    return tmp_path / "data"


@pytest.fixture()
def client(root: Path):
    termlog.REC.take()
    termlog.REC.drain_events()
    app = create_app(data_root=root, watch=False)
    with TestClient(app) as c:
        yield c


def _row(t: float | None = None, **extra) -> dict:
    t = time.time() if t is None else t
    h = [0] * (len(termlog.EDGES) + 1)
    h[2] = 50          # 50 frames under 17 ms
    h[7] = 3           # 3 frames 50–75 ms
    h[11] = 1          # 1 frame 200–300 ms
    return {
        "t": int(t // 60 * 60), "page": "w1",
        "frames": {"scroll": {"h": h, "max": 240}},
        "terms": {"t-1": {"p": "alpha", "b": "tmux", "in": 4000, "out": 12, "keys": 10, "pastes": 1, "wheels": 30}},
        "errors": {"js": 0, "fetch": 1},
        "findings": [{"t": int(t * 1000), "kind": "scroll-stall", "sid": "t-1", "p": "alpha", "doing": "scroll", "n": 240}],
        **extra,
    }


def _light(root: Path) -> Path:
    return termlog.log_dir(root) / f"light-{datetime.now().strftime('%Y-%m-%d')}.jsonl"


@pytest.mark.parametrize("mode", ["light", "full"])
def test_a_retried_terminal_batch_does_not_join_an_interrupted_record(root, tmp_path, mode, monkeypatch):
    monkeypatch.setattr(termlog, "REC", termlog.Recorder())
    now = time.time()
    termlog.set_mode(root, mode, now=now)
    batch = {"page": "w1", "rows": [_row(now)], "events": [[1, "frame", "t-1", 16.6, None]]}
    ready = tmp_path / "record-cut"
    interrupted = """
import builtins
import json
import sys
from pathlib import Path

from backend import hookshared, termlog

root, ready, mode, now, batch = sys.argv[1:]
root, ready = Path(root), Path(ready)


class CutWrite:
    def __init__(self, stream):
        self.stream = stream

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.stream.close()

    def __getattr__(self, key):
        return getattr(self.stream, key)

    def write(self, data):
        self.stream.write(data[:len(data) // 2])
        self.stream.flush()
        ready.touch()
        sys.stdin.buffer.read()
        raise AssertionError("interrupted terminal log writer was released")


def open_log(path, file_mode="r", *args, **kwargs):
    stream = builtins.open(path, file_mode, *args, **kwargs)
    if file_mode.startswith("a") and Path(path).name.startswith(f"{mode}-") and Path(path).suffix == ".jsonl":
        return CutWrite(stream)
    return stream


termlog.open = hookshared.open = open_log
termlog.accept(root, json.loads(batch), float(now))
"""
    command = [sys.executable, "-c", interrupted, str(root), str(ready), mode, str(now), json.dumps(batch)]
    with subprocess.Popen(command, cwd=Path(__file__).resolve().parents[1], stdin=subprocess.PIPE) as process:
        try:
            deadline = time.monotonic() + 15
            while process.poll() is None and not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert process.poll() is None and ready.exists()
        finally:
            process.kill()
            process.communicate(timeout=10)

    termlog.accept(root, batch, now)
    [path] = sorted(termlog.log_dir(root).glob(f"{mode}-*.jsonl"))
    lines = termlog._read_rows(path)
    assert len(lines) == 1 and lines[0]["page"] == "w1"
    if mode == "full":
        [light] = sorted(termlog.log_dir(root).glob("light-*.jsonl"))
        assert len([r for r in termlog._read_rows(light) if r.get("src") == "page"]) == 1


def test_light_is_the_default_and_a_batch_is_one_line_a_row(client, root) -> None:
    assert client.get("/api/terminal/log/mode").json()["mode"] == "light"
    r = client.post("/api/terminal/log", json={"page": "w1", "rows": [_row()], "events": [[1, "key", "t-1", 1, None]]})
    assert r.status_code == 200, r.text
    assert r.json()["mode"] == "light"
    lines = _light(root).read_text().splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["src"] == "page"
    # Light keeps no events.
    assert not list(termlog.log_dir(root).glob("full-*"))


def test_retry_after_a_kill_between_light_and_full_keeps_the_page_batch_once(root, tmp_path, monkeypatch):
    monkeypatch.setattr(termlog, "REC", termlog.Recorder())
    now = time.time()
    termlog.set_mode(root, "full", now=now)
    batch = {"page": "w1", "rows": [_row(now)], "events": [[1, "key", "t-1", 1, None]]}
    ready = tmp_path / "before-full"
    code = """
import json
import sys
from pathlib import Path

from backend import termlog

root, ready, now, payload = sys.argv[1:]
append = termlog._append


def pause_before_full(path, lines):
    if path.name.startswith("full-"):
        Path(ready).touch()
        sys.stdin.buffer.read()
        raise AssertionError("interrupted full writer was released")
    append(path, lines)


termlog._append = pause_before_full
termlog.accept(Path(root), json.loads(payload), float(now))
"""
    command = [sys.executable, "-c", code, str(root), str(ready), str(now), json.dumps(batch)]
    with subprocess.Popen(command, cwd=Path(__file__).resolve().parents[1], stdin=subprocess.PIPE) as child:
        try:
            deadline = time.monotonic() + 15
            while not ready.exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ready.exists() and child.poll() is None
        finally:
            child.kill()
            child.communicate(timeout=10)

    termlog.accept(root, batch, now)
    (light,) = termlog.log_dir(root).glob("light-*.jsonl")
    (full,) = termlog.log_dir(root).glob("full-*.jsonl")
    page_rows = [
        line for line in light.read_text(encoding="utf-8").splitlines()
        if json.loads(line)["src"] == "page"
    ]
    assert (len(page_rows), len(full.read_text(encoding="utf-8").splitlines())) == (1, 1)


def test_second_window_and_mid_full_interrupt_keep_distinct_pages_and_deduplicate_full_events(
    root, tmp_path, monkeypatch,
):
    monkeypatch.setattr(termlog, "REC", termlog.Recorder())
    now = time.time()
    termlog.set_mode(root, "full", now=now)

    termlog.accept(root, {"page": "w1", "rows": [{"t": 120}]}, now)
    termlog.accept(root, {"page": "w2", "rows": [{"t": 120}]}, now)
    (light,) = termlog.log_dir(root).glob("light-*.jsonl")
    pages = [
        json.loads(line).get("page")
        for line in light.read_text(encoding="utf-8").splitlines()
        if json.loads(line).get("src") == "page"
    ]
    assert pages == ["w1", "w2"]

    batch = {
        "page": "w3",
        "rows": [{"t": 180}],
        "events": [[10, "key", "t-1", 1, None], [20, "frame", "t-1", 16.5, None]],
    }
    ready = tmp_path / "mid-full"
    interrupted = """
import builtins
import json
import sys
from pathlib import Path

from backend import hookshared, termlog

root, ready, now, raw_batch = sys.argv[1:]


class CutSecondLine:
    def __init__(self, stream):
        self.stream = stream

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.stream.close()

    def __getattr__(self, key):
        return getattr(self.stream, key)

    def write(self, data):
        nl = data.find(b"\\n")
        if nl > 0 and len(data) > nl + 3:
            self.stream.write(data[: nl + 4])
            self.stream.flush()
            Path(ready).touch()
            sys.stdin.buffer.read()
            raise AssertionError("interrupted full batch writer was released")
        return self.stream.write(data)


def open_log(path, mode="r", *args, **kwargs):
    stream = builtins.open(path, mode, *args, **kwargs)
    if mode == "ab" and Path(path).name.startswith("full-"):
        return CutSecondLine(stream)
    return stream


termlog.open = hookshared.open = open_log
termlog.accept(Path(root), json.loads(raw_batch), float(now))
"""
    argv = [sys.executable, "-c", interrupted, str(root), str(ready), str(now), json.dumps(batch)]
    with subprocess.Popen(argv, cwd=Path(__file__).resolve().parents[1], stdin=subprocess.PIPE) as child:
        try:
            deadline = time.monotonic() + 15
            while not ready.exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ready.exists() and child.poll() is None
        finally:
            child.kill()
            child.communicate(timeout=10)

    termlog.accept(root, batch, now)
    (full,) = termlog.log_dir(root).glob("full-*.jsonl")
    full_events = [json.loads(line)["e"][1] for line in full.read_text(encoding="utf-8").splitlines()]
    assert full_events == ["key", "frame"]
    w3_light = [
        line for line in light.read_text(encoding="utf-8").splitlines()
        if json.loads(line).get("page") == "w3"
    ]
    assert len(w3_light) == 1


def test_full_retry_with_server_events_and_interleaved_window_deduplicates_per_page(
    root, tmp_path, monkeypatch,
):
    tmp_only = tmp_path / "isolated-tmp"
    tmp_only.mkdir()
    monkeypatch.setenv("TMPDIR", str(tmp_only))
    monkeypatch.setattr(termlog, "REC", termlog.Recorder())
    now = time.time()
    termlog.set_mode(root, "full", now=now)

    batch = {
        "page": "w1",
        "rows": [{"t": 120}, {"t": 180}],
        "events": [[10, "key", "t-1", 1, None], [20, "frame", "t-1", 16.5, None]],
    }
    ready = tmp_path / "partial-w1"
    interrupted = """
import builtins
import json
import sys
from pathlib import Path

from backend import hookshared, termlog

root, ready, now, raw_batch = sys.argv[1:]


class CutAfterFirstLine:
    def __init__(self, stream, tag):
        self.stream = stream
        self.tag = tag

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.stream.close()

    def __getattr__(self, key):
        return getattr(self.stream, key)

    def write(self, data):
        nl = data.find(b"\\n")
        if self.tag == "full" and nl > 0 and len(data) > nl + 3:
            self.stream.write(data[: nl + 4])
            self.stream.flush()
            Path(ready).touch()
            sys.stdin.buffer.read()
            raise AssertionError("interrupted w1 writer was released")
        return self.stream.write(data)


def open_log(path, mode="r", *args, **kwargs):
    stream = builtins.open(path, mode, *args, **kwargs)
    name = Path(path).name
    if mode == "ab" and name.startswith("light-"):
        return CutAfterFirstLine(stream, "light")
    if mode == "ab" and name.startswith("full-"):
        return CutAfterFirstLine(stream, "full")
    return stream


termlog.REC.send("t-1", 120.0, 64)
termlog.open = hookshared.open = open_log
termlog.accept(Path(root), json.loads(raw_batch), float(now))
"""
    env = {**os.environ, "TMPDIR": str(tmp_path / "child-tmp")}
    Path(env["TMPDIR"]).mkdir()
    argv = [sys.executable, "-c", interrupted, str(root), str(ready), str(now), json.dumps(batch)]
    with subprocess.Popen(argv, cwd=Path(__file__).resolve().parents[1], stdin=subprocess.PIPE, env=env) as child:
        try:
            deadline = time.monotonic() + 15
            while not ready.exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ready.exists() and child.poll() is None
        finally:
            child.kill()
            child.communicate(timeout=10)

    termlog.REC.send("t-2", 140.0, 32)
    termlog.accept(root, {"page": "w2", "rows": [{"t": 120}], "events": [[15, "wheel", "t-2", 4, None]]}, now)

    termlog.REC.send("t-1", 150.0, 48)
    termlog.accept(root, batch, now)
    termlog.REC.send("t-1", 160.0, 48)
    termlog.accept(root, batch, now)

    (light,) = termlog.log_dir(root).glob("light-*.jsonl")
    (full,) = termlog.log_dir(root).glob("full-*.jsonl")
    light_rows = [json.loads(line) for line in light.read_text(encoding="utf-8").splitlines()]
    w1_minutes = [r["t"] for r in light_rows if r.get("src") == "page" and r.get("page") == "w1"]
    w2_minutes = [r["t"] for r in light_rows if r.get("src") == "page" and r.get("page") == "w2"]
    assert w1_minutes == [120, 180]
    assert w2_minutes == [120]

    full_rows = [json.loads(line) for line in full.read_text(encoding="utf-8").splitlines()]
    w1_events = [r["e"][1] for r in full_rows if r.get("page") == "w1"]
    w2_events = [r["e"][1] for r in full_rows if r.get("page") == "w2"]
    server_events = [r["e"][1] for r in full_rows if r.get("src") == "server"]
    assert w1_events == ["key", "frame"]
    assert w2_events == ["wheel"]
    assert server_events == ["send", "send", "send"]

    assert (termlog.log_dir(root) / ".accept.lock").exists()
    assert list(tmp_only.iterdir()) == []
    assert list(Path(env["TMPDIR"]).iterdir()) == []


@pytest.mark.parametrize("tail_bytes", [1_000_000, 2_000_000, 5_000_000])
def test_unmarked_torn_tails_1mb_2mb_5mb_keep_committed_records_and_report_error(
    tmp_path, monkeypatch, tail_bytes: int,
):
    """Unmarked unterminated tails (1/2/5 MB) must never truncate committed records;
    at/over MAX_BATCH_BYTES the file stays untouched byte-for-byte with a visible error."""
    monkeypatch.setattr(termlog, "REC", termlog.Recorder())
    root = tmp_path / f"unmarked-{tail_bytes}"
    now = time.time()
    termlog.set_mode(root, "full", now=now)

    confirmed_light = [
        json.dumps({"t": 60 * (i + 1), "src": "page", "page": "w0"}, separators=(",", ":")).encode("utf-8") + b"\n"
        for i in range(40)
    ]
    light_head = b"".join(confirmed_light)
    light_path = termlog._light_path(root, termlog._day(now))
    light_path.parent.mkdir(parents=True, exist_ok=True)
    light_before = light_head + b"\x00" * tail_bytes
    light_path.write_bytes(light_before)

    confirmed_full = [
        json.dumps({"page": "w0", "e": [i + 1, "key", "t-1", 1, None]}, separators=(",", ":")).encode("utf-8") + b"\n"
        for i in range(40)
    ]
    full_head = b"".join(confirmed_full)
    full_path = termlog.log_dir(root) / f"full-{datetime.fromtimestamp(now).strftime('%Y%m%d-%H%M%S')}.jsonl"
    full_before = full_head + b"\x00" * tail_bytes
    full_path.write_bytes(full_before)

    res = termlog.accept(root, {"page": "w1", "rows": [{"t": 9000}], "events": [[99, "frame", "t-1", 16.0, None]]}, now)

    assert light_path.read_bytes()[: len(light_head)] == light_head
    assert full_path.read_bytes()[: len(full_head)] == full_head
    assert [r["t"] for r in termlog._read_rows(light_path) if r.get("page") == "w0"] == [60 * (i + 1) for i in range(40)]
    assert [r["e"][0] for r in termlog._read_rows(full_path) if r.get("page") == "w0"] == list(range(1, 41))

    if tail_bytes >= termlog.MAX_BATCH_BYTES:
        assert light_path.read_bytes() == light_before
        assert full_path.read_bytes() == full_before
        assert "refused to truncate" in res.get("error", "")
        assert "refused to truncate" in termlog.REC.error
        assert "refused to truncate" in termlog.summary(root, now=now).get("error", "")
        assert "refused to truncate" in termlog.report(root, now=now).get("error", "")
    else:
        assert light_path.stat().st_size > len(light_before)
        assert full_path.stat().st_size > len(full_before)
        assert any(r.get("t") == 9000 for r in termlog._read_rows(light_path))
        assert any(r.get("e", [None])[0] == 99 for r in termlog._read_rows(full_path))


@pytest.mark.parametrize("tail_bytes", [1_000_000, 2_097_152, 5_000_000])
def test_marked_incomplete_tails_1mb_2mb_5mb_bound_rollback_and_refuse_oversized(
    tmp_path, monkeypatch, tail_bytes: int,
):
    """With an append receipt, rollback removes strictly (start, size) up to MAX_BATCH_BYTES
    and never deletes bytes <= start; over the limit or past receipt.end it refuses truncation,
    leaves the file untouched byte-for-byte, and reports a visible error."""
    monkeypatch.setattr(termlog, "REC", termlog.Recorder())
    root = tmp_path / f"marked-{tail_bytes}"
    now = time.time()
    termlog.set_mode(root, "light", now=now)

    confirmed = [
        json.dumps({"t": 60 * (i + 1), "src": "page", "page": "w0"}, separators=(",", ":")).encode("utf-8") + b"\n"
        for i in range(40)
    ]
    head = b"".join(confirmed)
    light_path = termlog._light_path(root, termlog._day(now))
    light_path.parent.mkdir(parents=True, exist_ok=True)
    before = head + b"x" * tail_bytes
    light_path.write_bytes(before)

    marker = file_safety.append_receipt_path(light_path)
    marker.write_text(json.dumps({
        "v": 1,
        "file": light_path.name,
        "start": len(head),
        "end": len(head) + tail_bytes + 64,
        "sha256": "a" * 64,
    }), encoding="utf-8")

    res = termlog.accept(root, {"page": "w1", "rows": [{"t": 9000}]}, now)
    assert light_path.read_bytes()[: len(head)] == head
    assert [r["t"] for r in termlog._read_rows(light_path) if r.get("page") == "w0"] == [60 * (i + 1) for i in range(40)]

    if tail_bytes <= termlog.MAX_BATCH_BYTES:
        assert not marker.exists()
        assert "error" not in res
        rows = termlog._read_rows(light_path)
        assert [r["t"] for r in rows if r.get("page") == "w1"] == [9000]
        assert light_path.stat().st_size < len(head) + 1024
    else:
        assert light_path.read_bytes() == before
        assert marker.exists()
        assert "refused to truncate" in res.get("error", "")
        assert "refused to truncate" in termlog.summary(root, now=now).get("error", "")

    root_over = tmp_path / f"over-end-{tail_bytes}"
    termlog.set_mode(root_over, "light", now=now)
    path_over = termlog._light_path(root_over, termlog._day(now))
    path_over.parent.mkdir(parents=True, exist_ok=True)
    path_over.write_bytes(before)
    marker_over = file_safety.append_receipt_path(path_over)
    marker_over.write_text(json.dumps({
        "v": 1,
        "file": path_over.name,
        "start": len(head),
        "end": len(head) + 128,
        "sha256": "b" * 64,
    }), encoding="utf-8")
    res_over = termlog.accept(root_over, {"page": "w1", "rows": [{"t": 9000}]}, now)
    assert path_over.read_bytes() == before
    assert marker_over.exists()
    assert "refused to truncate" in res_over.get("error", "")
    assert "refused to truncate" in termlog.summary(root_over, now=now).get("error", "")


def test_marker_edge_cases_sha_match_mismatch_corrupt_and_truncate_oserror(tmp_path, monkeypatch):
    import hashlib

    monkeypatch.setattr(termlog, "REC", termlog.Recorder())
    now = time.time()

    root1 = tmp_path / "sha-match"
    termlog.set_mode(root1, "light", now=now)
    p1 = termlog._light_path(root1, termlog._day(now))
    p1.parent.mkdir(parents=True, exist_ok=True)
    line1 = json.dumps({"t": 60, "page": "w1", "src": "page"}, separators=(",", ":")).encode("utf-8") + b"\n"
    p1.write_bytes(line1)
    m1 = file_safety.append_receipt_path(p1)
    m1.write_text(json.dumps({
        "v": 1, "file": p1.name, "start": 0, "end": len(line1),
        "sha256": hashlib.sha256(line1).hexdigest(),
    }), encoding="utf-8")
    r1 = termlog.accept(root1, {"page": "w1", "rows": [{"t": 60}]}, now)
    assert "error" not in r1
    assert not m1.exists()
    assert [r["t"] for r in termlog._read_rows(p1)] == [60]

    root2 = tmp_path / "sha-mismatch"
    termlog.set_mode(root2, "light", now=now)
    p2 = termlog._light_path(root2, termlog._day(now))
    p2.parent.mkdir(parents=True, exist_ok=True)
    p2.write_bytes(line1)
    m2 = file_safety.append_receipt_path(p2)
    m2.write_text(json.dumps({
        "v": 1, "file": p2.name, "start": 0, "end": len(line1), "sha256": "0" * 64,
    }), encoding="utf-8")
    r2 = termlog.accept(root2, {"page": "w1", "rows": [{"t": 120}]}, now)
    assert p2.read_bytes() == line1
    assert m2.exists()
    assert "refused to truncate" in r2.get("error", "")

    root3 = tmp_path / "corrupt-marker"
    termlog.set_mode(root3, "light", now=now)
    p3 = termlog._light_path(root3, termlog._day(now))
    p3.parent.mkdir(parents=True, exist_ok=True)
    p3.write_bytes(line1)
    m3 = file_safety.append_receipt_path(p3)
    m3.write_text("{broken", encoding="utf-8")
    r3 = termlog.accept(root3, {"page": "w1", "rows": [{"t": 120}]}, now)
    assert p3.read_bytes() == line1
    assert m3.exists()
    assert "refused to recover" in r3.get("error", "")

    root4 = tmp_path / "truncate-oserror"
    termlog.set_mode(root4, "light", now=now)
    p4 = termlog._light_path(root4, termlog._day(now))
    p4.parent.mkdir(parents=True, exist_ok=True)
    partial = line1 + b'{"t":120'
    p4.write_bytes(partial)
    m4 = file_safety.append_receipt_path(p4)
    m4.write_text(json.dumps({
        "v": 1, "file": p4.name, "start": len(line1), "end": len(line1) + 40, "sha256": "c" * 64,
    }), encoding="utf-8")

    real_open = open

    def fail_rplus(path, mode="r", *args, **kwargs):
        if Path(path) == p4 and mode == "r+b":
            raise PermissionError("simulated truncate failure")
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr("builtins.open", fail_rplus)
    r4 = termlog.accept(root4, {"page": "w1", "rows": [{"t": 120}]}, now)
    assert p4.read_bytes() == partial
    assert m4.exists()
    assert "failed to recover" in r4.get("error", "")


def test_valid_http_batch_expanding_over_2mb_in_full_mode_recovers_and_deduplicates(tmp_path, monkeypatch):
    """A valid <2 MB HTTP batch whose full-mode JSONL serialization exceeds MAX_BATCH_BYTES
    must chunk writes so crash recovery never self-blocks, and retry must not duplicate events."""
    monkeypatch.setattr(termlog, "REC", termlog.Recorder())
    root = tmp_path / "big-full-batch"
    now = time.time()
    termlog.set_mode(root, "full", now=now)

    events = [[i, "paste", "sid-alpha-01", 42, "x" * 45] for i in range(19_000)]
    batch = {"page": "window-main-01", "rows": [], "events": events}
    raw_http = json.dumps(batch, separators=(",", ":")).encode("utf-8")
    assert len(raw_http) <= termlog.MAX_BATCH_BYTES

    serialized_len = sum(
        len(json.dumps({"page": "window-main-01", "e": e}, separators=(",", ":")).encode("utf-8")) + 1
        for e in events
    )
    assert serialized_len > termlog.MAX_BATCH_BYTES

    real_append_bytes = termlog._append_bytes

    def cut_first_chunk(path: Path, text: str, *, lock_held: bool = True) -> None:
        if path.name.startswith("full-"):
            with open(path, "ab") as fh:
                fh.write(text.encode("utf-8")[:100])
                fh.flush()
            return
        real_append_bytes(path, text, lock_held=lock_held)

    monkeypatch.setattr(termlog, "_append_bytes", cut_first_chunk)
    with pytest.raises(OSError, match="short terminal log append"):
        termlog.accept(root, batch, now)
    (full_path,) = termlog.log_dir(root).glob("full-*.jsonl")
    marker = file_safety.append_receipt_path(full_path)
    assert marker.exists()
    marker_info = json.loads(marker.read_text(encoding="utf-8"))
    assert marker_info["end"] - marker_info["start"] <= termlog.MAX_BATCH_BYTES
    assert full_path.stat().st_size == 100

    monkeypatch.setattr(termlog, "_append_bytes", real_append_bytes)
    res_recover = termlog.accept(root, batch, now)
    assert "error" not in res_recover
    assert not marker.exists()
    assert len(full_path.read_text(encoding="utf-8").splitlines()) == 19_000

    res_retry = termlog.accept(root, batch, now)
    assert "error" not in res_retry
    assert len(full_path.read_text(encoding="utf-8").splitlines()) == 19_000

    root2 = tmp_path / "big-full-chunk2-cut"
    termlog.set_mode(root2, "full", now=now)
    full_writes = 0

    def cut_second_chunk(path: Path, text: str, *, lock_held: bool = True) -> None:
        nonlocal full_writes
        if path.name.startswith("full-"):
            full_writes += 1
            if full_writes == 2:
                with open(path, "ab") as fh:
                    fh.write(text.encode("utf-8")[:100])
                    fh.flush()
                return
        real_append_bytes(path, text, lock_held=lock_held)

    monkeypatch.setattr(termlog, "_append_bytes", cut_second_chunk)
    with pytest.raises(OSError, match="short terminal log append"):
        termlog.accept(root2, batch, now)
    assert full_writes == 2
    (full_path2,) = termlog.log_dir(root2).glob("full-*.jsonl")
    assert file_safety.append_receipt_path(full_path2).exists()

    monkeypatch.setattr(termlog, "_append_bytes", real_append_bytes)
    res_recover2 = termlog.accept(root2, batch, now)
    assert "error" not in res_recover2
    assert not file_safety.append_receipt_path(full_path2).exists()
    lines2 = full_path2.read_text(encoding="utf-8").splitlines()
    assert len(lines2) == 19_000
    assert [json.loads(line)["e"][0] for line in (lines2[0], lines2[-1])] == [0.0, 18999.0]


def test_multi_chunk_retry_across_5mb_full_rotation_and_interleaved_window_does_not_duplicate_chunk1(
    tmp_path, monkeypatch,
):
    """When chunk 1 pushes full-01.jsonl >= FULL_FILE_BYTES, chunk 2 crashes, an interleaved
    window w2 rolls back chunk 2 and rotates into full-02.jsonl, a retry of w1 must inspect
    prev_fulls backwards across the rotation boundary and never duplicate chunk 1."""
    monkeypatch.setattr(termlog, "REC", termlog.Recorder())
    root = tmp_path / "rotate-dedup"
    now = 1_765_000_000.0
    termlog.set_mode(root, "full", now=now)

    # Pre-seed full-01.jsonl to ~3.5 MB so chunk 1 (~2 MB) crosses FULL_FILE_BYTES (5 MB).
    d = termlog.log_dir(root)
    d.mkdir(parents=True, exist_ok=True)
    full_01 = d / f"full-{datetime.fromtimestamp(now).strftime('%Y%m%d-%H%M%S')}.jsonl"
    seed_line = json.dumps({"page": "seed", "e": [0, "paste", "s0", 1, "z" * 60]}, separators=(",", ":")).encode("utf-8") + b"\n"
    seed_count = (3_500_000 // len(seed_line)) + 1
    full_01.write_bytes(seed_line * seed_count)

    events = [[i, "paste", "sid-rot-01", 42, "x" * 45] for i in range(19_000)]
    batch_w1 = {"page": "window-rot-01", "rows": [], "events": events}
    real_append_bytes = termlog._append_bytes
    full_writes = 0

    def cut_second_chunk(path: Path, text: str, *, lock_held: bool = True) -> None:
        nonlocal full_writes
        if path.name.startswith("full-"):
            full_writes += 1
            if full_writes == 2:
                with open(path, "ab") as fh:
                    fh.write(text.encode("utf-8")[:120])
                    fh.flush()
                return
        real_append_bytes(path, text, lock_held=lock_held)

    monkeypatch.setattr(termlog, "_append_bytes", cut_second_chunk)
    with pytest.raises(OSError, match="short terminal log append"):
        termlog.accept(root, batch_w1, now)
    assert full_writes == 2 and file_safety.append_receipt_path(full_01).exists()
    monkeypatch.setattr(termlog, "_append_bytes", real_append_bytes)

    # Interleaved w2 at now + 1 settles full_01 (>= 5 MB) and rotates into full_02.
    termlog.accept(root, {"page": "window-rot-02", "rows": [], "events": [[1, "key", "s2", 1, None]]}, now + 1)
    full_files = sorted(d.glob("full-*.jsonl"))
    assert len(full_files) == 2 and not file_safety.append_receipt_path(full_01).exists()

    # w1 retries at now + 2: chunk 1 in full_01 + chunk 2 in full_02 = exact 19_000 w1 events.
    res_retry = termlog.accept(root, batch_w1, now + 2)
    assert "error" not in res_retry
    w1_total = 0
    for fp in sorted(d.glob("full-*.jsonl")):
        for ln in fp.read_text(encoding="utf-8").splitlines():
            if json.loads(ln).get("page") == "window-rot-01":
                w1_total += 1
    assert w1_total == 19_000


def test_recoverable_receipts_on_older_files_settle_before_housekeep_prune(tmp_path, monkeypatch):
    """A valid recoverable .append.tmp left at 23:59:59 or before rotation must be settled at
    the start of accept() before housekeep so _prune removes aged recovered files instead of
    pinning them forever."""
    monkeypatch.setattr(termlog, "REC", termlog.Recorder())
    root = tmp_path / "settle-before-prune"
    t0 = 1_765_000_000.0
    termlog.set_mode(root, "full", now=t0)

    old_light = termlog._light_path(root, termlog._day(t0))
    old_light.parent.mkdir(parents=True, exist_ok=True)
    good_light = json.dumps({"t": 60, "page": "w0", "src": "page"}, separators=(",", ":")).encode("utf-8") + b"\n"
    partial_light = b'{"t":120,"page":"w0"'
    file_safety.write_append_receipt(old_light, len(good_light), partial_light + b"}\n")
    old_light.write_bytes(good_light + partial_light)

    old_full = termlog.log_dir(root) / f"full-{datetime.fromtimestamp(t0).strftime('%Y%m%d-%H%M%S')}.jsonl"
    good_full = json.dumps({"page": "w0", "e": [1, "key", "s0", 1, None]}, separators=(",", ":")).encode("utf-8") + b"\n"
    partial_full = b'{"page":"w0","e":[2'
    file_safety.write_append_receipt(old_full, len(good_full), partial_full + b"]}\n")
    old_full.write_bytes(good_full + partial_full)
    old_mtime = t0 - (termlog.FULL_KEEP_DAYS + 5) * 86400
    os.utime(old_full, (old_mtime, old_mtime))

    future = t0 + (termlog.LIGHT_KEEP_DAYS + 5) * 86400
    termlog.set_mode(root, "full", now=future)
    res = termlog.accept(root, {"page": "w1", "rows": [{"t": 180}], "events": [[3, "key", "s1", 1, None]]}, future)
    assert "error" not in res
    assert not file_safety.append_receipt_path(old_light).exists()
    assert not file_safety.append_receipt_path(old_full).exists()
    assert not old_light.exists()
    assert not old_full.exists()


def test_error_persists_across_rotation_and_midnight_and_prune_keeps_damaged_file(tmp_path, monkeypatch):
    """Rotation to a newer full file or crossing midnight must never wipe REC.error or
    accept()['error'] while an older file remains unrecovered, and _prune must keep it."""
    monkeypatch.setattr(termlog, "REC", termlog.Recorder())
    root = tmp_path / "rotate-persist"
    now = 1_765_000_000.0
    termlog.set_mode(root, "full", now=now)

    confirmed = json.dumps({"page": "w0", "e": [1, "key", "t-1", 1, None]}, separators=(",", ":")).encode("utf-8") + b"\n"
    damaged_full = termlog.log_dir(root) / f"full-{datetime.fromtimestamp(now).strftime('%Y%m%d-%H%M%S')}.jsonl"
    damaged_full.parent.mkdir(parents=True, exist_ok=True)
    damaged_bytes = confirmed + b"\x00" * 5_000_000
    damaged_full.write_bytes(damaged_bytes)

    r0 = termlog.accept(root, {"page": "w1", "rows": [], "events": [[2, "frame", "t-1", 16.0, None]]}, now)
    assert "refused to truncate" in r0.get("error", "")
    r1 = termlog.accept(root, {"page": "w1", "rows": [], "events": [[3, "frame", "t-1", 16.0, None]]}, now + 1)
    r2 = termlog.accept(root, {"page": "w1", "rows": [], "events": [[4, "frame", "t-1", 16.0, None]]}, now + 2)
    assert "refused to truncate" in r1.get("error", "")
    assert "refused to truncate" in r2.get("error", "")
    assert "refused to truncate" in termlog.REC.error
    assert "refused to truncate" in termlog.summary(root, now=now + 2).get("error", "")
    assert damaged_full.read_bytes() == damaged_bytes

    old_mtime = now - (termlog.FULL_KEEP_DAYS + 5) * 86400
    os.utime(damaged_full, (old_mtime, old_mtime))
    monkeypatch.setattr(termlog, "FULL_TOTAL_BYTES", 100)
    termlog.housekeep(root, now + 2)
    assert damaged_full.exists()
    assert damaged_full.read_bytes() == damaged_bytes

    root_light = tmp_path / "midnight-persist"
    termlog.set_mode(root_light, "light", now=now)
    old_light = termlog._light_path(root_light, termlog._day(now))
    old_light.parent.mkdir(parents=True, exist_ok=True)
    old_light_bytes = (
        json.dumps({"t": 60, "page": "w0", "src": "page"}, separators=(",", ":")).encode("utf-8") + b"\n"
        + b"\x00" * 2_000_000
    )
    old_light.write_bytes(old_light_bytes)

    next_month = now + (termlog.LIGHT_KEEP_DAYS + 5) * 86400
    r_next = termlog.accept(root_light, {"page": "w1", "rows": [{"t": 120}]}, next_month)
    assert "refused to truncate" in r_next.get("error", "")
    assert "refused to truncate" in termlog.REC.error
    assert old_light.exists()
    assert old_light.read_bytes() == old_light_bytes


def test_server_events_are_preserved_when_full_recovery_is_refused(tmp_path, monkeypatch):
    """REC.events must not be drained when full-log recovery is refused."""
    monkeypatch.setattr(termlog, "REC", termlog.Recorder())
    root = tmp_path / "keep-server-events"
    now = time.time()
    termlog.set_mode(root, "full", now=now)

    full_path = termlog.log_dir(root) / f"full-{datetime.fromtimestamp(now).strftime('%Y%m%d-%H%M%S')}.jsonl"
    full_path.parent.mkdir(parents=True, exist_ok=True)
    committed = json.dumps({"page": "w0", "e": [1, "key", "t-1", 1, None]}, separators=(",", ":")).encode("utf-8") + b"\n"
    full_path.write_bytes(committed)
    marker = file_safety.append_receipt_path(full_path)
    marker.write_text("{corrupt", encoding="utf-8")

    termlog.REC.send("t-1", 120.0, 64)
    termlog.REC.tmux_call("capture-pane", 15.0)
    assert termlog.REC.peek()["events"] == 2

    res_refused = termlog.accept(root, {"page": "w1", "rows": [], "events": []}, now)
    assert "refused to recover" in res_refused.get("error", "")
    assert termlog.REC.has_events()
    assert termlog.REC.peek()["events"] == 2
    assert full_path.read_bytes() == committed

    marker.unlink()
    res_ok = termlog.accept(root, {"page": "w1", "rows": [], "events": []}, now)
    assert "error" not in res_ok
    assert not termlog.REC.has_events()
    server_kinds = [r["e"][1] for r in termlog._read_rows(full_path) if r.get("src") == "server"]
    assert server_kinds == ["send", "tmux"]


def test_two_processes_concurrent_termlog_accept_serialize_and_deduplicate_without_loss(tmp_path, monkeypatch):
    monkeypatch.setattr(termlog, "REC", termlog.Recorder())
    root = tmp_path / "two-proc-termlog"
    now = 1_765_000_000.0
    termlog.set_mode(root, "full", now=now)
    worker = """
import sys
from pathlib import Path
from backend import termlog

r = Path(sys.argv[1])
page = sys.argv[2]
now = float(sys.argv[3])
for i in range(15):
    batch = {
        "page": page,
        "rows": [{"t": 60 * (i + 1)}],
        "events": [[i * 10 + 1, "key", "s1", 1, None], [i * 10 + 2, "frame", "s1", 12.0, None]],
    }
    termlog.accept(r, batch, now)
    termlog.accept(r, batch, now)
"""
    cwd = Path(__file__).resolve().parents[1]
    p1 = subprocess.Popen([sys.executable, "-c", worker, str(root), "winA", str(now)], cwd=cwd)
    p2 = subprocess.Popen([sys.executable, "-c", worker, str(root), "winB", str(now)], cwd=cwd)
    assert p1.wait(timeout=30) == 0 and p2.wait(timeout=30) == 0
    (light,) = termlog.log_dir(root).glob("light-*.jsonl")
    (full,) = termlog.log_dir(root).glob("full-*.jsonl")
    light_rows = termlog._read_rows(light)
    assert [r["t"] for r in light_rows if r.get("page") == "winA"] == [60 * (i + 1) for i in range(15)]
    assert [r["t"] for r in light_rows if r.get("page") == "winB"] == [60 * (i + 1) for i in range(15)]
    full_rows = termlog._read_rows(full)
    assert len([r for r in full_rows if r.get("page") == "winA"]) == 30
    assert len([r for r in full_rows if r.get("page") == "winB"]) == 30
    assert not list(termlog.log_dir(root).glob(file_safety.APPEND_RECEIPT_GLOB))


def test_off_keeps_nothing(client, root) -> None:
    assert client.post("/api/terminal/log/mode", json={"mode": "off"}).json()["mode"] == "off"
    assert client.post("/api/terminal/log", json={"rows": [_row()]}).json()["kept"] == 0
    assert not _light(root).exists()


def test_full_keeps_the_events_and_turns_itself_back_to_light(client, root) -> None:
    m = client.post("/api/terminal/log/mode", json={"mode": "full", "hours": 1}).json()
    assert m["mode"] == "full" and m["full_until"] > time.time() + 3500
    r = client.post("/api/terminal/log", json={"page": "w1", "rows": [], "events": [[1, "key", "t-1", 1, None], [2, "frame", "", 16.6, None]]})
    assert r.json()["kept"] == 2
    full = list(termlog.log_dir(root).glob("full-*.jsonl"))
    assert len(full) == 1 and len(full[0].read_text().splitlines()) == 2
    # The hour is over: the mode reads Light at once, and the next batch writes it back.
    later = time.time() + 3700
    assert termlog.mode(root, later)["mode"] == "light"
    assert termlog.accept(root, {"rows": [_row(later)]}, later)["mode"] == "light"
    assert app_settings.load(root)["terminal.log"] == "light"


def test_full_switched_on_in_settings_gets_its_two_hours(client, root) -> None:
    app_settings.save(root, {"terminal.log": "full"})
    now = time.time()
    got = termlog.accept(root, {"rows": []}, now)
    assert got["mode"] == "full"
    assert abs(got["full_until"] - (now + 2 * 3600)) < 5


def test_a_wrong_batch_is_refused_and_writes_nothing(client, root) -> None:
    for bad in ({"rows": "x"}, {"rows": [{"no": "t"}]}, {"rows": [_row()] * 21}, {"events": [["t", "k"]]},
                {"rows": [_row()], "events": [[1]]}, [1, 2]):
        r = client.post("/api/terminal/log", json=bad)
        assert r.status_code == 422, (bad, r.text)
    assert not termlog.log_dir(root).exists() or not list(termlog.log_dir(root).iterdir())


def test_a_batch_over_its_size_is_refused(client, root) -> None:
    big = {"rows": [], "events": [[1, "key", "x" * 100, 1, 1]] * 30_000}
    r = client.post("/api/terminal/log", content=json.dumps(big), headers={"content-type": "application/json"})
    assert r.status_code in (413, 422)
    assert not _light(root).exists()


def test_long_strings_are_cut_and_unknown_keys_dropped(client, root) -> None:
    row = _row(extra_key="y", findings=[{"t": 1, "kind": "fetch", "what": "z" * 5000}])
    client.post("/api/terminal/log", json={"rows": [row]})
    got = json.loads(_light(root).read_text())
    assert "extra_key" not in got
    assert len(got["findings"][0]["what"]) == termlog.MAX_TEXT


def test_old_light_files_go_after_14_days_and_full_files_keep_their_cap(root, monkeypatch) -> None:
    d = termlog.log_dir(root)
    d.mkdir(parents=True)
    (d / "light-2000-01-01.jsonl").write_text("{}\n")
    keep = d / f"light-{datetime.now().strftime('%Y-%m-%d')}.jsonl"
    keep.write_text("{}\n")
    monkeypatch.setattr(termlog, "FULL_TOTAL_BYTES", 2500)
    for i in range(4):
        p = d / f"full-2026010{i}-000000.jsonl"
        p.write_text("x" * 1000)
        os.utime(p, (time.time() - 100 + i, time.time() - 100 + i))
    termlog.housekeep(root)
    assert not (d / "light-2000-01-01.jsonl").exists()
    assert keep.exists()
    # The two newest fit under 2500 bytes; the older go.
    assert sorted(p.name for p in d.glob("full-*")) == ["full-20260102-000000.jsonl", "full-20260103-000000.jsonl"]


def test_full_files_rotate_at_their_size(root, monkeypatch) -> None:
    monkeypatch.setattr(termlog, "FULL_FILE_BYTES", 300)
    termlog.set_mode(root, "full")
    now = time.time()
    for i in range(5):
        termlog.accept(root, {"events": [[i, "frame", "", 16.0, None]] * 5}, now + i)
    assert len(list(termlog.log_dir(root).glob("full-*.jsonl"))) >= 2


def test_the_server_adds_its_own_minute_with_tmux_timeouts(client, root) -> None:
    termlog.REC.tmux_call("capture-pane", 2001, timed_out=True)
    termlog.REC.tmux_call("display-message", 4)
    with termlog.timed("write", "t-1", 10):
        pass
    client.post("/api/terminal/log", json={"rows": [_row()]})
    rows = [json.loads(x) for x in _light(root).read_text().splitlines()]
    server = [r for r in rows if r["src"] == "server"]
    assert len(server) == 1
    assert server[0]["tmux"]["capture-pane"]["timeouts"] == 1
    assert any(f["kind"] == "tmux-timeout" for f in server[0]["findings"])
    s = client.get("/api/terminal/log/summary").json()
    assert s["server"]["tmux"]["capture-pane"]["timeouts"] == 1
    assert s["by_kind"]["tmux-timeout"] == 1


def test_the_summary_reads_the_day_back(client, root) -> None:
    client.post("/api/terminal/log", json={"rows": [_row()]})
    s = client.get("/api/terminal/log/summary").json()
    assert s["totals"]["frames"] == 54
    assert s["totals"]["slow"] == 4          # 3 at 50–75 ms and 1 at 200–300 ms
    assert s["totals"]["stalls"] == 1
    assert s["totals"]["errors"] == 1
    assert s["totals"]["in"] == 4000
    assert s["totals"]["p50"] == 17
    assert s["totals"]["max"] == 240
    assert s["findings"][0]["kind"] == "scroll-stall"
    assert sum(h["frames"] for h in s["hours"]) == 54
    assert client.get("/api/terminal/log/summary?day=bad").status_code == 422


def test_reading_writes_nothing(client, root) -> None:
    app_settings.save(root, {"terminal.log": "full"})
    before = app_settings.load(root)
    client.get("/api/terminal/log/mode")
    client.get("/api/terminal/log/summary")
    client.get("/api/terminal/log/report")
    assert app_settings.load(root) == before
    assert not (termlog.log_dir(root) / "state.json").exists()


def test_the_report_is_a_file_with_versions_and_settings_and_no_text(client, root) -> None:
    termlog.set_mode(root, "full")
    client.post("/api/terminal/log", json={"page": "w1", "rows": [_row()], "events": [[time.time() * 1000, "paste", "t-1", 21, "native"]]})
    r = client.get("/api/terminal/log/report")
    assert r.status_code == 200
    assert "attachment" in r.headers["content-disposition"]
    got = r.json()
    assert got["versions"]["slightly_parallel"]
    assert got["system"]["os"]
    assert got["settings"]["terminal.log"] == "full"
    assert len(got["full_last_hour"]) == 1
    assert SECRET not in r.text


def test_mode_switch_is_the_operators_and_checked(client) -> None:
    assert client.post("/api/terminal/log/mode", json={"mode": "loud"}).status_code == 422
    assert client.post("/api/terminal/log/mode", json={"mode": "full", "hours": 99}).status_code == 422
    assert client.post("/api/terminal/log/mode", json={"mode": "full", "agent_id": "cc-abc"}).status_code >= 400
    assert client.get("/api/terminal/log/mode").json()["mode"] == "light"


def test_percentile_reads_the_bucket_edges() -> None:
    h = [0] * (len(termlog.EDGES) + 1)
    h[2] = 95
    h[-1] = 5
    assert termlog.percentile(h, 0.5) == 17
    assert termlog.percentile(h, 0.95) == 17
    assert termlog.percentile(h, 0.99, top=1500) == 1500


def test_a_tmux_call_that_times_out_is_counted(root, monkeypatch) -> None:
    import subprocess

    from backend import termlib

    termlog.REC.take()
    termlog.REC.mode = "light"

    def slow(*a, **k):
        raise subprocess.TimeoutExpired("tmux", 2)

    monkeypatch.setattr(termlib.subprocess, "run", slow)
    monkeypatch.setattr(termlib, "tmux_argv", lambda root, *args: ["tmux", *args])
    with pytest.raises(termlib.TmuxError):
        termlib.tmux(root, "capture-pane", timeout=2)
    row = termlog.REC.take()
    assert row is not None and row["tmux"]["capture-pane"]["timeouts"] == 1
    assert row["findings"][0]["kind"] == "tmux-timeout"


def test_retry_across_midnight_deduplicates_light_row_written_before_full_interrupt(tmp_path, monkeypatch) -> None:
    root = tmp_path / "midnight-retry"
    t = datetime(2026, 12, 18, 23, 59, 59).timestamp()
    termlog.set_mode(root, "full", now=t)
    batch = {
        "page": "w1",
        "rows": [{"page": "w1", "t": int(t // 60 * 60)}],
        "events": [[1, "key", "t-1", 1, None]],
    }
    real_append = termlog._append

    def interrupt_before_full(path: Path, lines: list[str]) -> None:
        if path.name.startswith("full-"):
            raise OSError("interrupted before full append")
        real_append(path, lines)

    monkeypatch.setattr(termlog, "REC", termlog.Recorder())
    monkeypatch.setattr(termlog, "_append", interrupt_before_full)
    with pytest.raises(OSError, match="interrupted before full append"):
        termlog.accept(root, batch, t)

    monkeypatch.setattr(termlog, "_append", real_append)
    monkeypatch.setattr(termlog, "REC", termlog.Recorder())
    res = termlog.accept(root, batch, t + 2.0)
    assert "error" not in res

    d = termlog.log_dir(root)
    light_page_rows = [
        r for p in sorted(d.glob("light-*.jsonl"))
        for r in termlog._read_rows(p)
        if r.get("src") == "page" and r.get("page") == "w1"
    ]
    full_page_events = [
        r for p in sorted(d.glob("full-*.jsonl"))
        for r in termlog._read_rows(p)
        if r.get("page") == "w1"
    ]
    assert len(light_page_rows) == 1
    assert len(full_page_events) == 1


def test_history_read_oserror_refuses_batch_without_appending_duplicates(tmp_path, monkeypatch) -> None:
    import builtins

    root = tmp_path / "history-read-fault"
    t = 1_765_000_000.0
    termlog.set_mode(root, "full", now=t)
    batch = {
        "page": "w1",
        "rows": [{"page": "w1", "t": int(t // 60 * 60)}],
        "events": [[1, "key", "t-1", 1, None]],
    }
    monkeypatch.setattr(termlog, "REC", termlog.Recorder())
    termlog.accept(root, batch, t)

    real_open = builtins.open

    def fail_recent_read(file, mode="r", *args, **kwargs):
        p = Path(file)
        if mode == "rb" and (p.name.startswith("light-") or p.name.startswith("full-")):
            raise OSError("simulated history read failure")
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(termlog, "REC", termlog.Recorder())
    monkeypatch.setattr(termlog, "open", fail_recent_read, raising=False)
    with pytest.raises(OSError, match="simulated history read failure"):
        termlog.accept(root, batch, t + 1.0)

    monkeypatch.undo()
    monkeypatch.setattr(termlog, "REC", termlog.Recorder())
    termlog.accept(root, batch, t + 2.0)

    d = termlog.log_dir(root)
    light_page_rows = [
        r for p in sorted(d.glob("light-*.jsonl"))
        for r in termlog._read_rows(p)
        if r.get("src") == "page" and r.get("page") == "w1"
    ]
    full_page_events = [
        r for p in sorted(d.glob("full-*.jsonl"))
        for r in termlog._read_rows(p)
        if r.get("page") == "w1"
    ]
    assert len(light_page_rows) == 1
    assert len(full_page_events) == 1


def test_short_append_bytes_on_full_raises_and_preserves_retry_and_server_events(tmp_path, monkeypatch) -> None:
    root = tmp_path / "short-full-append"
    t = 1_765_000_000.0
    termlog.set_mode(root, "full", now=t)
    batch = {
        "page": "w1",
        "rows": [{"page": "w1", "t": int(t // 60 * 60)}],
        "events": [[1, "key", "t-1", 1, None]],
    }
    rec = termlog.Recorder()
    rec.mode = "full"
    rec.tmux_call("send-keys", 620.0)
    monkeypatch.setattr(termlog, "REC", rec)

    real_append_bytes = termlog._append_bytes

    def short_full_write(path: Path, text: str, *, lock_held: bool = True) -> None:
        if path.name.startswith("full-"):
            with open(path, "ab") as fh:
                fh.write(text.encode("utf-8")[:5])
                fh.flush()
            return
        real_append_bytes(path, text, lock_held=lock_held)

    monkeypatch.setattr(termlog, "_append_bytes", short_full_write)
    with pytest.raises(OSError, match="short terminal log append"):
        termlog.accept(root, batch, t)
    assert rec.has_events()

    monkeypatch.setattr(termlog, "_append_bytes", real_append_bytes)
    res = termlog.accept(root, batch, t + 1.0)
    assert "error" not in res

    d = termlog.log_dir(root)
    light_page_rows = [
        r for p in sorted(d.glob("light-*.jsonl"))
        for r in termlog._read_rows(p)
        if r.get("src") == "page" and r.get("page") == "w1"
    ]
    full_rows = [
        r for p in sorted(d.glob("full-*.jsonl"))
        for r in termlog._read_rows(p)
    ]
    assert len(light_page_rows) == 1
    assert len([r for r in full_rows if r.get("page") == "w1"]) == 1
    assert len([r for r in full_rows if r.get("src") == "server"]) == 1


def test_concurrent_recorder_writes_during_light_and_full_append_are_never_lost(tmp_path, monkeypatch) -> None:
    from collections import deque

    # 1. REC.write arriving while _append(light_path, ...) is running must not be wiped by light commit.
    root1 = tmp_path / "during-light"
    t = 1_765_000_000.0
    rec1 = termlog.Recorder()
    monkeypatch.setattr(termlog, "REC", rec1)
    termlog.set_mode(root1, "full", now=t)
    batch = {
        "page": "w1",
        "rows": [{"page": "w1", "t": int(t // 60 * 60)}],
        "events": [[1, "key", "t-1", 1, None]],
    }
    rec1.write("old", 1.0, 10)
    real_append = termlog._append
    injected_light = False

    def append_with_concurrent_light_write(path: Path, *args, **kwargs) -> None:
        nonlocal injected_light
        if not injected_light and path.name.startswith("light-"):
            injected_light = True
            rec1.write("during", 1.0, 20)
        real_append(path, *args, **kwargs)

    monkeypatch.setattr(termlog, "_append", append_with_concurrent_light_write)
    termlog.accept(root1, batch, t)
    monkeypatch.setattr(termlog, "_append", real_append)
    termlog.accept(root1, {"page": "w1", "rows": [], "events": []}, t + 1.0)

    d1 = termlog.log_dir(root1)
    light_server_rows = [
        r for p in sorted(d1.glob("light-*.jsonl"))
        for r in termlog._read_rows(p)
        if r.get("src") == "server"
    ]
    full_server_sids = [
        r["e"][2] for p in sorted(d1.glob("full-*.jsonl"))
        for r in termlog._read_rows(p)
        if r.get("src") == "server"
    ]
    assert sum(r["writes"]["n"] for r in light_server_rows) == 2
    assert full_server_sids == ["old", "during"]

    # 2. Bounded REC.events (maxlen=2) full before accept: a concurrent REC.write during _append(full_path, ...)
    #    must not be evicted or dropped when the staged slice commits.
    root2 = tmp_path / "during-full-bounded"
    rec2 = termlog.Recorder()
    rec2.events = deque(maxlen=2)
    monkeypatch.setattr(termlog, "REC", rec2)
    termlog.set_mode(root2, "full", now=t)
    rec2.write("old-1", 1.0, 10)
    rec2.write("old-2", 1.0, 15)
    injected_full = False

    def append_with_concurrent_full_write(path: Path, *args, **kwargs) -> None:
        nonlocal injected_full
        if not injected_full and path.name.startswith("full-"):
            injected_full = True
            rec2.write("during", 1.0, 20)
        real_append(path, *args, **kwargs)

    monkeypatch.setattr(termlog, "_append", append_with_concurrent_full_write)
    termlog.accept(root2, batch, t)
    monkeypatch.setattr(termlog, "_append", real_append)
    termlog.accept(root2, {"page": "w1", "rows": [], "events": []}, t + 1.0)

    d2 = termlog.log_dir(root2)
    full_sids_2 = [
        r["e"][2] for p in sorted(d2.glob("full-*.jsonl"))
        for r in termlog._read_rows(p)
        if r.get("src") == "server"
    ]
    assert full_sids_2 == ["old-1", "old-2", "during"]


def test_receipt_unlink_error_and_multichunk_partial_commit_never_duplicate_server_slices(
    tmp_path, monkeypatch
) -> None:
    t = 1_765_000_000.0
    batch = {
        "page": "w1",
        "rows": [{"page": "w1", "t": int(t // 60 * 60)}],
        "events": [[1, "key", "t-1", 1, None]],
    }
    real_unlink = Path.unlink

    # 1. PermissionError on unlinking .full-*.append.tmp AND .light-*.append.tmp after bytes landed.
    for target_prefix in (".full-", ".light-"):
        root = tmp_path / f"unlink-err-{target_prefix.strip('.-')}"
        rec = termlog.Recorder()
        monkeypatch.setattr(termlog, "REC", rec)
        termlog.set_mode(root, "full", now=t)
        rec.write("old", 1.0, 10)

        def fail_receipt_unlink(self: Path, *args, _prefix=target_prefix, **kwargs) -> None:
            if self.name.startswith(_prefix) and self.name.endswith(".append.tmp"):
                raise PermissionError(f"blocked unlink on {self.name}")
            real_unlink(self, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(Path, "unlink", fail_receipt_unlink)
            with pytest.raises(PermissionError, match="blocked unlink"):
                termlog.accept(root, batch, t)

        res = termlog.accept(root, batch, t + 1.0)
        assert "error" not in res
        d = termlog.log_dir(root)
        light_rows = [r for p in sorted(d.glob("light-*.jsonl")) for r in termlog._read_rows(p)]
        full_rows = [r for p in sorted(d.glob("full-*.jsonl")) for r in termlog._read_rows(p)]
        assert len([r for r in light_rows if r.get("src") == "page" and r.get("page") == "w1"]) == 1
        assert len([r for r in light_rows if r.get("src") == "server"]) == 1
        assert len([r for r in full_rows if r.get("page") == "w1"]) == 1
        assert len([r for r in full_rows if r.get("src") == "server"]) == 1

    # 2. Multi-chunk full batch where server events span across chunk 1 and chunk 2:
    #    both chunk-1 receipt unlink failure AND chunk-2 short write keep every server event once.
    big_page_events = [[i, "paste", "sid-m", 42, "p" * 45] for i in range(18_000)]
    big_batch = {"page": "w-multi", "rows": [{"page": "w-multi", "t": int(t // 60 * 60)}], "events": big_page_events}
    real_append_bytes = termlog._append_bytes

    for mode_case in ("chunk1_unlink_err", "chunk2_short_write"):
        root_m = tmp_path / f"multichunk-{mode_case}"
        rec_m = termlog.Recorder()
        monkeypatch.setattr(termlog, "REC", rec_m)
        termlog.set_mode(root_m, "full", now=t)
        for idx in range(5_000):
            rec_m.write(f"srv-{idx}", 1.0, 10)

        with monkeypatch.context() as patch:
            if mode_case == "chunk1_unlink_err":
                unlinks = 0

                def fail_first_full_unlink(self: Path, *args, **kwargs) -> None:
                    nonlocal unlinks
                    if self.name.startswith(".full-") and self.name.endswith(".append.tmp"):
                        unlinks += 1
                        if unlinks == 1:
                            raise PermissionError("chunk 1 unlink denied")
                    real_unlink(self, *args, **kwargs)

                patch.setattr(Path, "unlink", fail_first_full_unlink)
                with pytest.raises(PermissionError, match="chunk 1 unlink denied"):
                    termlog.accept(root_m, big_batch, t)
                assert unlinks == 1
                (partial_full,) = termlog.log_dir(root_m).glob("full-*.jsonl")
                chunk1_count = len(partial_full.read_text(encoding="utf-8").splitlines())
                assert 18_000 < chunk1_count < 23_000
            else:
                chunks = 0

                def cut_chunk_two(path: Path, text: str, *, lock_held: bool = True) -> None:
                    nonlocal chunks
                    if path.name.startswith("full-"):
                        chunks += 1
                        if chunks == 2:
                            with open(path, "ab") as fh:
                                fh.write(text.encode("utf-8")[:32])
                                fh.flush()
                            return
                    real_append_bytes(path, text, lock_held=lock_held)

                patch.setattr(termlog, "_append_bytes", cut_chunk_two)
                with pytest.raises(OSError, match="short terminal log append"):
                    termlog.accept(root_m, big_batch, t)
                assert chunks == 2

        res_m = termlog.accept(root_m, big_batch, t + 1.0)
        assert "error" not in res_m
        dm = termlog.log_dir(root_m)
        full_m = [r for p in sorted(dm.glob("full-*.jsonl")) for r in termlog._read_rows(p)]
        assert len([r for r in full_m if r.get("page") == "w-multi"]) == 18_000
        srv_sids = [r["e"][2] for r in full_m if r.get("src") == "server"]
        assert srv_sids == [f"srv-{idx}" for idx in range(5_000)]

    # 3. Two genuine identical server writes at the exact same timestamp across two separate accepts
    #    are both preserved (confirmation is by chunk receipt, not string suppression).
    root_same = tmp_path / "genuine-identical-timestamps"
    rec_same = termlog.Recorder()
    monkeypatch.setattr(termlog, "REC", rec_same)
    termlog.set_mode(root_same, "full", now=t)
    with monkeypatch.context() as patch:
        patch.setattr(termlog.time, "time", lambda: t)
        rec_same.write("dup-ok", 1.0, 10)
        termlog.accept(root_same, {"page": "w1", "rows": [], "events": []}, t)
        rec_same.write("dup-ok", 1.0, 10)
        termlog.accept(root_same, {"page": "w1", "rows": [], "events": []}, t)
    ds = termlog.log_dir(root_same)
    full_same = [
        r for p in sorted(ds.glob("full-*.jsonl"))
        for r in termlog._read_rows(p)
        if r.get("src") == "server"
    ]
    assert len(full_same) == 2


def test_receipt_unlink_error_then_second_process_accept_does_not_duplicate_server_slices(
    tmp_path, monkeypatch
) -> None:
    """When process A writes a chunk, fails to unlink its receipt, and process B settles that
    receipt before A retries, A must verify its chunk digest against disk under the shared lock
    and never duplicate server rows or events."""
    t = 1_765_000_000.0
    batch_a = {
        "page": "w-a",
        "rows": [{"page": "w-a", "t": int(t // 60 * 60)}],
        "events": [[1, "key", "t-a", 1, None]],
    }
    batch_b = {
        "page": "w-b",
        "rows": [{"page": "w-b", "t": int(t // 60 * 60)}],
        "events": [[2, "wheel", "t-b", 4, None]],
    }
    cwd = Path(__file__).resolve().parents[1]
    real_unlink = Path.unlink
    proc_b_script = (
        "import json, sys; from pathlib import Path; from backend import termlog; "
        "root, raw_batch, now_s, sid = sys.argv[1:]; "
        "termlog.REC.mode = 'full'; "
        "termlog.REC.write(sid, 1.0, 20); "
        "res = termlog.accept(Path(root), json.loads(raw_batch), float(now_s)); "
        "assert 'error' not in res, res"
    )

    for target_prefix in (".light-", ".full-"):
        root = tmp_path / f"two-proc-unlink-{target_prefix.strip('.-')}"
        rec = termlog.Recorder()
        monkeypatch.setattr(termlog, "REC", rec)
        termlog.set_mode(root, "full", now=t)
        rec.write("srv-a", 1.0, 10)

        def fail_receipt_unlink(self: Path, *args, _prefix=target_prefix, **kwargs) -> None:
            if self.name.startswith(_prefix) and self.name.endswith(".append.tmp"):
                raise PermissionError(f"blocked unlink on {self.name}")
            real_unlink(self, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(Path, "unlink", fail_receipt_unlink)
            with pytest.raises(PermissionError, match="blocked unlink"):
                termlog.accept(root, batch_a, t)

        assert list(termlog.log_dir(root).glob(f"{target_prefix}*.append.tmp"))

        # Process B settles the receipt and appends its own rows/events so file size > end.
        run_b = subprocess.run(
            [sys.executable, "-c", proc_b_script, str(root), json.dumps(batch_b), str(t + 0.5), "srv-b"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert run_b.returncode == 0, run_b.stderr
        assert not list(termlog.log_dir(root).glob(file_safety.APPEND_RECEIPT_GLOB))

        res_retry = termlog.accept(root, batch_a, t + 1.0)
        assert "error" not in res_retry

        d = termlog.log_dir(root)
        light_rows = [r for p in sorted(d.glob("light-*.jsonl")) for r in termlog._read_rows(p)]
        full_rows = [r for p in sorted(d.glob("full-*.jsonl")) for r in termlog._read_rows(p)]

        assert len([r for r in light_rows if r.get("src") == "page" and r.get("page") == "w-a"]) == 1
        assert len([r for r in light_rows if r.get("src") == "page" and r.get("page") == "w-b"]) == 1
        light_server = [r for r in light_rows if r.get("src") == "server"]
        assert len(light_server) == 2
        assert sorted(list((r.get("terms") or {}).keys()) for r in light_server) == [["srv-a"], ["srv-b"]]

        assert len([r for r in full_rows if r.get("page") == "w-a"]) == 1
        assert len([r for r in full_rows if r.get("page") == "w-b"]) == 1
        full_server_sids = [r["e"][2] for r in full_rows if r.get("src") == "server"]
        assert sorted(full_server_sids) == ["srv-a", "srv-b"]

    # Multi-chunk full batch: chunk 1 unlink fails, process B settles chunk 1 receipt and appends,
    # then process A retries and writes only the remaining server events once.
    root_m = tmp_path / "two-proc-multichunk-full"
    rec_m = termlog.Recorder()
    monkeypatch.setattr(termlog, "REC", rec_m)
    termlog.set_mode(root_m, "full", now=t)
    big_page_events = [[i, "paste", "sid-m", 42, "p" * 45] for i in range(18_000)]
    big_batch = {
        "page": "w-multi",
        "rows": [{"page": "w-multi", "t": int(t // 60 * 60)}],
        "events": big_page_events,
    }
    for idx in range(5_000):
        rec_m.write(f"srv-{idx}", 1.0, 10)

    unlinks = 0

    def fail_first_full_unlink(self: Path, *args, **kwargs) -> None:
        nonlocal unlinks
        if self.name.startswith(".full-") and self.name.endswith(".append.tmp"):
            unlinks += 1
            if unlinks == 1:
                raise PermissionError("chunk 1 unlink denied")
        real_unlink(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", fail_first_full_unlink)
        with pytest.raises(PermissionError, match="chunk 1 unlink denied"):
            termlog.accept(root_m, big_batch, t)
    assert unlinks == 1

    run_b_multi = subprocess.run(
        [sys.executable, "-c", proc_b_script, str(root_m), json.dumps(batch_b), str(t + 0.5), "srv-b"],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert run_b_multi.returncode == 0, run_b_multi.stderr
    assert not list(termlog.log_dir(root_m).glob(file_safety.APPEND_RECEIPT_GLOB))

    res_m = termlog.accept(root_m, big_batch, t + 1.0)
    assert "error" not in res_m
    dm = termlog.log_dir(root_m)
    full_m = [r for p in sorted(dm.glob("full-*.jsonl")) for r in termlog._read_rows(p)]
    assert len([r for r in full_m if r.get("page") == "w-multi"]) == 18_000
    assert len([r for r in full_m if r.get("page") == "w-b"]) == 1
    srv_sids = [r["e"][2] for r in full_m if r.get("src") == "server"]
    assert srv_sids.count("srv-b") == 1
    assert [s for s in srv_sids if s != "srv-b"] == [f"srv-{idx}" for idx in range(5_000)]


def test_same_length_chunk_written_by_second_process_after_rollback_never_drops_server_slice(
    tmp_path, monkeypatch
) -> None:
    """If process A's write is cut short and process B rolls it back and writes its own chunk of
    the exact same byte range [start, end) with a different SHA-256 (whether B's receipt is gone
    or still present), process A must not drop its staged server slice."""
    t = 1_765_000_000.0
    real_append_bytes = termlog._append_bytes

    for keep_b_receipt in (False, True):
        root = tmp_path / f"same-len-collision-receipt-{keep_b_receipt}"
        rec_a = termlog.Recorder()
        monkeypatch.setattr(termlog, "REC", rec_a)
        termlog.set_mode(root, "light", now=t)
        rec_a.write("sid-aaaa", 1.0, 10)

        def short_light_write(path: Path, text: str, *, lock_held: bool = True) -> None:
            if path.name.startswith("light-"):
                with open(path, "ab") as fh:
                    fh.write(text.encode("utf-8")[:12])
                    fh.flush()
                return
            real_append_bytes(path, text, lock_held=lock_held)

        with monkeypatch.context() as patch:
            patch.setattr(termlog, "_append_bytes", short_light_write)
            with pytest.raises(OSError, match="short terminal log append"):
                termlog.accept(root, {"page": "w-a", "rows": [], "events": []}, t)

        light_path = termlog._light_path(root, termlog._day(t))
        receipt_a = file_safety.append_receipt_path(light_path)
        info_a = json.loads(receipt_a.read_text(encoding="utf-8"))
        start_a, end_a = info_a["start"], info_a["end"]

        # Process B rolls back A's partial chunk and writes its own same-length server row.
        settled_by_b = file_safety.settle_append_receipt(
            light_path, max_rollback_bytes=termlog.MAX_BATCH_BYTES, strict=True, force_fsync=True
        )
        assert settled_by_b.status == "rolled_back"
        assert light_path.stat().st_size == start_a

        rec_b = termlog.Recorder()
        rec_b.mode = "light"
        rec_b.write("sid-bbbb", 1.0, 10)
        b_row = rec_b.stage_rows(t)[0][1]
        b_row["t"] = int(t // 60 * 60)
        b_bytes = (json.dumps(b_row, separators=(",", ":")) + "\n").encode("utf-8")
        assert len(b_bytes) == end_a - start_a
        if keep_b_receipt:
            file_safety.write_append_receipt(light_path, start_a, b_bytes)
        with open(light_path, "ab") as fh:
            fh.write(b_bytes)
            fh.flush()
        assert light_path.stat().st_size == end_a

        # Process A retries: digest at [start_a, end_a) is B's, not A's -> A must keep & write sid-aaaa.
        res = termlog.accept(root, {"page": "w-a", "rows": [], "events": []}, t + 1.0)
        assert "error" not in res
        rows = termlog._read_rows(light_path)
        sids = [next(iter((r.get("terms") or {}).keys())) for r in rows if r.get("src") == "server"]
        assert sids == ["sid-bbbb", "sid-aaaa"]


def test_pending_chunk_reconciles_before_prune_across_persistent_refusal_drain_and_read_oserror(
    tmp_path, monkeypatch
) -> None:
    """Cover the remaining pending-chunk invariants:
    1) reconciliation runs before housekeep/_prune so an aged file's committed chunk is not duplicated;
    2) a persistently refused receipt on day 1 does not duplicate day 1's committed row into day 2;
    3) drain_events() in light mode does not wipe pending light chunks;
    4) an OSError reading disk during reconciliation propagates without duplicating or dropping."""
    import builtins

    t = 1_765_000_000.0
    real_unlink = Path.unlink
    real_open = builtins.open

    # 1. Reconcile before housekeep/_prune.
    root_prune = tmp_path / "reconcile-before-prune"
    rec_prune = termlog.Recorder()
    monkeypatch.setattr(termlog, "REC", rec_prune)
    termlog.set_mode(root_prune, "light", now=t)
    rec_prune.write("srv-aged", 1.0, 10)

    def fail_light_unlink(self: Path, *args, **kwargs) -> None:
        if self.name.startswith(".light-") and self.name.endswith(".append.tmp"):
            raise PermissionError("blocked light unlink")
        real_unlink(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", fail_light_unlink)
        with pytest.raises(PermissionError, match="blocked light unlink"):
            termlog.accept(root_prune, {"page": "w1", "rows": [], "events": []}, t)

    aged_light = termlog._light_path(root_prune, termlog._day(t))
    settled = file_safety.settle_append_receipt(
        aged_light, max_rollback_bytes=termlog.MAX_BATCH_BYTES, strict=True, force_fsync=True
    )
    assert settled.status == "committed"

    future = t + (termlog.LIGHT_KEEP_DAYS + 5) * 86400
    res_future = termlog.accept(root_prune, {"page": "w1", "rows": [{"t": int(future // 60 * 60)}]}, future)
    assert "error" not in res_future
    assert not aged_light.exists()
    new_light = termlog._light_path(root_prune, termlog._day(future))
    assert [r for r in termlog._read_rows(new_light) if r.get("src") == "server"] == []

    # 2. Persistent unlink PermissionError across midnight: day 1 stays refused, day 2 has no duplicate.
    root_mid = tmp_path / "persistent-unlink-midnight"
    rec_mid = termlog.Recorder()
    monkeypatch.setattr(termlog, "REC", rec_mid)
    termlog.set_mode(root_mid, "light", now=t)
    rec_mid.write("srv-day1", 1.0, 10)
    day1_receipt = file_safety.append_receipt_path(termlog._light_path(root_mid, termlog._day(t)))

    def fail_day1_unlink(self: Path, *args, **kwargs) -> None:
        if self == day1_receipt:
            raise PermissionError("persistent day1 unlink failure")
        real_unlink(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", fail_day1_unlink)
        with pytest.raises(PermissionError, match="persistent day1 unlink failure"):
            termlog.accept(root_mid, {"page": "w1", "rows": [], "events": []}, t)
        day2 = t + 86400
        res_day2 = termlog.accept(root_mid, {"page": "w1", "rows": [{"t": int(day2 // 60 * 60)}]}, day2)
        assert "failed to clear marker" in res_day2.get("error", "")

    day2_light = termlog._light_path(root_mid, termlog._day(day2))
    assert [r for r in termlog._read_rows(day2_light) if r.get("src") == "server"] == []

    # 3. drain_events() must not wipe pending light chunks.
    root_drain = tmp_path / "drain-keeps-light-pending"
    rec_drain = termlog.Recorder()
    monkeypatch.setattr(termlog, "REC", rec_drain)
    termlog.set_mode(root_drain, "light", now=t)
    rec_drain.write("srv-light-keep", 1.0, 10)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", fail_light_unlink)
        with pytest.raises(PermissionError, match="blocked light unlink"):
            termlog.accept(root_drain, {"page": "w1", "rows": [], "events": []}, t)
    rec_drain.drain_events()
    light_drain = termlog._light_path(root_drain, termlog._day(t))
    assert file_safety.settle_append_receipt(light_drain, strict=True).status == "committed"
    res_drain = termlog.accept(root_drain, {"page": "w1", "rows": [], "events": []}, t + 1.0)
    assert "error" not in res_drain
    assert len([r for r in termlog._read_rows(light_drain) if r.get("src") == "server"]) == 1

    # 4. OSError reading disk during reconciliation propagates without appending duplicates.
    root_err = tmp_path / "reconcile-read-oserror"
    rec_err = termlog.Recorder()
    monkeypatch.setattr(termlog, "REC", rec_err)
    termlog.set_mode(root_err, "light", now=t)
    rec_err.write("srv-read-err", 1.0, 10)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", fail_light_unlink)
        with pytest.raises(PermissionError, match="blocked light unlink"):
            termlog.accept(root_err, {"page": "w1", "rows": [], "events": []}, t)
    light_err = termlog._light_path(root_err, termlog._day(t))
    assert file_safety.settle_append_receipt(light_err, strict=True).status == "committed"

    def fail_light_read(file, mode="r", *args, **kwargs):
        if Path(file) == light_err and mode == "rb":
            raise PermissionError("simulated disk read failure")
        return real_open(file, mode, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(builtins, "open", fail_light_read)
        with pytest.raises(PermissionError, match="simulated disk read failure"):
            termlog.accept(root_err, {"page": "w1", "rows": [], "events": []}, t + 1.0)

    res_after = termlog.accept(root_err, {"page": "w1", "rows": [], "events": []}, t + 2.0)
    assert "error" not in res_after
    assert len([r for r in termlog._read_rows(light_err) if r.get("src") == "server"]) == 1


def test_switching_data_root_a_to_b_to_a_isolates_pending_and_staged_server_slices(
    tmp_path, monkeypatch
) -> None:
    """Hot-swapping data_root (A -> B -> A) on one shared Recorder must never leak A's staged
    server rows/events into B and must never let B's off/light mode wipe A's pending or
    uncommitted slices."""
    t = 1_765_000_000.0
    batch_a = {
        "page": "A",
        "rows": [{"page": "A", "t": int(t // 60 * 60)}],
        "events": [[1, "key", "t-a", 1, None]],
    }
    empty_b = {"page": "B", "rows": [], "events": []}
    cwd = Path(__file__).resolve().parents[1]
    real_unlink = Path.unlink
    real_append_bytes = termlog._append_bytes
    p2_script = (
        "import json, sys; from pathlib import Path; from backend import termlog; "
        "root, raw_batch, now_s = sys.argv[1:]; "
        "res = termlog.accept(Path(root), json.loads(raw_batch), float(now_s)); "
        "assert 'error' not in res, res"
    )

    # 1. Receipt unlink failure on A (.full- and .light-), P2 settles A, P1 switches to B
    #    (in full, light, and off modes) with an empty batch, then switches back to A.
    for target_prefix in (".full-", ".light-"):
        for b_mode in ("full", "light", "off"):
            root_a = tmp_path / f"switch-a-{target_prefix.strip('.-')}-{b_mode}"
            root_b = tmp_path / f"switch-b-{target_prefix.strip('.-')}-{b_mode}"
            rec = termlog.Recorder()
            monkeypatch.setattr(termlog, "REC", rec)
            termlog.set_mode(root_b, b_mode, now=t)
            termlog.set_mode(root_a, "full", now=t)
            rec.write("old", 1.0, 10)

            def fail_target_unlink(self: Path, *args, _prefix=target_prefix, **kwargs) -> None:
                if self.name.startswith(_prefix) and self.name.endswith(".append.tmp"):
                    raise PermissionError(f"blocked unlink on {self.name}")
                real_unlink(self, *args, **kwargs)

            with monkeypatch.context() as patch:
                patch.setattr(Path, "unlink", fail_target_unlink)
                with pytest.raises(PermissionError, match="blocked unlink"):
                    termlog.accept(root_a, batch_a, t)

            # P2 settles A's receipt and exits.
            run_p2 = subprocess.run(
                [sys.executable, "-c", p2_script, str(root_a), json.dumps(batch_a), str(t + 1.0)],
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert run_p2.returncode == 0, run_p2.stderr
            assert not list(termlog.log_dir(root_a).glob(file_safety.APPEND_RECEIPT_GLOB))

            # P1 switches to B with an empty batch: B must receive zero server rows/events.
            res_b = termlog.accept(root_b, empty_b, t + 2.0)
            assert "error" not in res_b
            db = termlog.log_dir(root_b)
            b_light = [r for p in sorted(db.glob("light-*.jsonl")) for r in termlog._read_rows(p)]
            b_full = [r for p in sorted(db.glob("full-*.jsonl")) for r in termlog._read_rows(p)]
            assert [r for r in b_light if r.get("src") == "server"] == []
            assert [r for r in b_full if r.get("src") == "server"] == []

            # P1 switches back to A: A reconciles its committed chunk and never duplicates 'old'.
            res_a = termlog.accept(root_a, batch_a, t + 3.0)
            assert "error" not in res_a
            da = termlog.log_dir(root_a)
            a_light = [r for p in sorted(da.glob("light-*.jsonl")) for r in termlog._read_rows(p)]
            a_full = [r for p in sorted(da.glob("full-*.jsonl")) for r in termlog._read_rows(p)]
            a_light_srv = [r for r in a_light if r.get("src") == "server"]
            a_full_srv = [r["e"][2] for r in a_full if r.get("src") == "server"]
            assert len(a_light_srv) == 1
            assert list((a_light_srv[0].get("terms") or {}).keys()) == ["old"]
            assert a_full_srv == ["old"]

    # 2. Short write on A rolled back by P2: visiting B in off/light mode must neither steal
    #    nor wipe A's uncommitted server slice before P1 returns to A.
    for b_mode in ("off", "light"):
        root_a = tmp_path / f"rollback-a-{b_mode}"
        root_b = tmp_path / f"rollback-b-{b_mode}"
        rec = termlog.Recorder()
        monkeypatch.setattr(termlog, "REC", rec)
        termlog.set_mode(root_b, b_mode, now=t)
        termlog.set_mode(root_a, "full", now=t)
        rec.write("keep-a", 1.0, 10)

        def short_full(path: Path, text: str, *, lock_held: bool = True) -> None:
            if path.name.startswith("full-"):
                with open(path, "ab") as fh:
                    fh.write(text.encode("utf-8")[:10])
                    fh.flush()
                return
            real_append_bytes(path, text, lock_held=lock_held)

        with monkeypatch.context() as patch:
            patch.setattr(termlog, "_append_bytes", short_full)
            with pytest.raises(OSError, match="short terminal log append"):
                termlog.accept(root_a, batch_a, t)

        run_p2 = subprocess.run(
            [sys.executable, "-c", p2_script, str(root_a), json.dumps({"page": "other", "rows": [], "events": []}), str(t + 1.0)],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert run_p2.returncode == 0, run_p2.stderr

        res_b = termlog.accept(root_b, empty_b, t + 2.0)
        assert "error" not in res_b
        db = termlog.log_dir(root_b)
        assert [r for p in sorted(db.glob("full-*.jsonl")) for r in termlog._read_rows(p) if r.get("src") == "server"] == []

        res_a = termlog.accept(root_a, batch_a, t + 3.0)
        assert "error" not in res_a
        da = termlog.log_dir(root_a)
        a_full_srv = [
            r["e"][2]
            for p in sorted(da.glob("full-*.jsonl"))
            for r in termlog._read_rows(p)
            if r.get("src") == "server"
        ]
        assert a_full_srv == ["keep-a"]


# ------------------------------------------------ every page, and the ultra-log

def _page_row(**extra) -> dict:
    """A minute of a page as the page sends it, with a terminal on it: words of the user's wherever a row can hold them."""
    return _row(1_700_000_040, where="window", scroll={"smooth": 3}, paste={"native": 1}, sock={"reconnects": 1},
                longtasks={"n": 2, "max": 300, "ms": 420}, fetch={f"GET /api/project/{SECRET} 500": 1},
                mem={"heap": 1000, "heap_limit": 9000, "app_kb": 70, "procs": [{"type": SECRET, "kb": 5, "cpu": 1}]},
                self={"ms": 1.5, "events": 0},
                routes={"/agent/:id": {"active_ms": 5000, "frames": 300, "frames_over_50": 4, "frames_over_200": 1, "frame_max_ms": 340}},
                api={"/api/tasks/:id": {"n": 3, "ms": 90, "max": 60, "failed": 1}}, **extra)


@pytest.fixture()
def told(tmp_path, client):
    """The client records of what the test sends, read back from the ultra-log's files."""
    folder = tmp_path / "ultralog"
    ultralog.configure(False)
    recorder = ultralog.Recorder(folder)

    def read() -> list[dict]:
        recorder.close()
        return [e for e in ultralog.read(folder) if e["kind"] == "client"]
    with ultralog.configured(recorder):
        yield read
    recorder.close()


def _send(client, *rows: dict) -> None:
    got = client.post("/api/terminal/log", json={"page": "w1", "rows": list(rows)})
    assert got.status_code == 200, got.text


def _kept(root: Path) -> list[dict]:
    return [r for r in termlog._read_rows(_light(root)) if r["src"] == "page"]


def test_the_pages_the_server_knows_are_the_applications() -> None:
    """The page's test holds the same file equal to its router's table."""
    shared = (Path(__file__).parent / "fixtures" / "page_routes.json").read_text(encoding="utf-8")
    assert json.loads(shared) == sorted(termlog.PAGE_ROUTES)


def test_a_page_is_named_from_the_list_or_not_at_all(client, root) -> None:
    counts = {"active_ms": 100, "frames": 6, "frame_max_ms": 40}
    strange = ["/notes/meeting-with-bob", "/meeting", "/project/alpha", "/agent/:name", "/kanban?q=word", "/Kanban", "kanban", ""]
    _send(client, _row(routes={"/kanban": counts, **{name: counts for name in strange}}))
    [row] = _kept(root)
    assert row["routes"] == {"/kanban": counts, "other": {"active_ms": 800, "frames": 48, "frame_max_ms": 40}}


def test_a_request_is_named_as_the_server_names_its_route(client, root) -> None:
    one = {"n": 1, "ms": 10, "max": 10}
    sent = ["/api/terminal/sessions/:id/pos", "/api/project/alpha", "/api/project/beta", "/api/notes/feed", "/api/nothing/meeting-with-bob",
            "/api/meeting", "/kanban", "meeting"]
    _send(client, _row(api={name: one for name in sent}))
    [row] = _kept(root)
    assert row["api"] == {
        "/api/terminal/sessions/{sid}/pos": one, "/api/project/{code}": {"n": 2, "ms": 20, "max": 10},
        "/api/notes/feed": one, "other": {"n": 4, "ms": 40, "max": 10},
    }


def test_failed_requests_in_fetch_fold_their_routes_and_keep_no_secret(client, root) -> None:
    many = {f"GET {r.path} 500": 1 for r in list(route_table.api_routes(client.app))[:80] if "{" not in r.path and r.path.startswith("/api/")}
    forged = {
        f"GET /api/project/{SECRET} 500": 2,
        "GET /api/project/beta 500": 3,
        "post /api/tasks/:id 0": 1,
        f"GET /api/nothing/{SECRET} 502": 4,
        f"{SECRET} /api/tasks/:id 500": 5,
        f"GET /api/tasks/:id {SECRET}": 6,
        SECRET: 7,
        "GET /api/notes/feed 500": SECRET,
        "GET /api/notes/feed 503": True,
    }
    _send(client, _row(fetch=forged), _row(1_700_000_100, fetch=many), _row(1_700_000_160, fetch=[SECRET]))
    first, second, third = _kept(root)
    assert first["fetch"] == {
        "GET /api/project/{code} 500": 5,
        "POST /api/tasks/{task_id} 0": 1,
        "GET other 502": 4,
        "other /api/tasks/{task_id} 500": 5,
        "GET /api/tasks/{task_id} other": 6,
        "other": 7,
    }
    assert len(second["fetch"]) == termlog.MAX_API_ROUTES + 1 and second["fetch"]["other"] == len(many) - termlog.MAX_API_ROUTES
    assert "fetch" not in third
    assert SECRET not in _light(root).read_text(encoding="utf-8")
    assert SECRET not in client.get("/api/terminal/log/report").text


def test_a_row_with_an_impossible_minute_is_refused(client) -> None:
    for bad_t in (-60, -1, 10**13, termlog.MAX_MINUTE_S + 1, float("inf"), float("-inf"), float("nan")):
        with pytest.raises(ValueError, match="minute, t"):
            termlog.validate({"page": "w1", "rows": [{**_row(), "t": bad_t}]})
    for bad_t in (-60, -1, 10**13, termlog.MAX_MINUTE_S + 1):
        r = client.post("/api/terminal/log", json={"page": "w1", "rows": [{**_row(), "t": bad_t}]})
        assert r.status_code == 422
    for edge_t in (0, termlog.MAX_MINUTE_S):
        r = client.post("/api/terminal/log", json={"page": "w1", "rows": [{**_row(), "t": edge_t}]})
        assert r.status_code == 200


def test_no_route_of_the_server_is_lost_when_its_ids_are_folded(client) -> None:
    """The page writes :id where the server has a name in braces. Each route is found, under a name of its own shape."""
    app = client.app
    name = route_table.names(app)
    paths = {r.path for r in route_table.api_routes(app) if r.path.startswith("/api/")}
    shape = {p: re.sub(r"\{[^{}]+\}", ":id", p) for p in paths}
    assert len(paths) > 300 and {p for p in paths if shape[name(shape[p])] != shape[p]} == set()
    assert {name(p) for p in paths if "{" not in p} == {p for p in paths if "{" not in p}


def test_a_request_has_the_name_its_own_record_has(client, tmp_path) -> None:
    asked = ["/api/tasks/tk_00000001", "/api/project/alpha", "/api/notes/feed", "/api/kanban/meeting", "/api/terminal/log/mode"]
    ultralog.configure(False)
    with ultralog.Recorder(tmp_path / "ultralog") as recorder, ultralog.configured(recorder):
        for address in asked:
            client.get(address)
    recorded = [e["route"] for e in ultralog.read(tmp_path / "ultralog") if e["kind"] == "request"]
    name = route_table.names(client.app)
    assert [name(address) for address in asked] == [r if r.startswith("/api/") else "other" for r in recorded]


def test_the_names_and_numbers_of_a_row_are_bounded(client, root) -> None:
    routes = {name: {"frames": 1} for name in sorted(termlog.PAGE_ROUTES)}
    api = {r.path: {"n": 1, "ms": 1} for r in route_table.api_routes(client.app) if "{" not in r.path and r.path.startswith("/api/")}
    _send(client, _row(routes=routes, api=api))
    _send(client, _row(routes={"/kanban": {"frames": SECRET, "word": 3, SECRET: 1}, "/notes": [SECRET], "/files": {"frames": True}}, api=SECRET))
    first, second = _kept(root)
    assert len(first["routes"]) == termlog.MAX_PAGE_ROUTES + 1 and first["routes"]["other"] == {"frames": len(routes) - termlog.MAX_PAGE_ROUTES}
    assert len(first["api"]) == termlog.MAX_API_ROUTES + 1
    assert "routes" not in second and "api" not in second


def test_a_client_record_has_these_keys_and_no_others(client, told) -> None:
    _send(client, _page_row(inputs=[SECRET], keys={"a": 1}))
    [record] = told()
    assert set(record) == {"ts", "kind", "trace", "schema", "t", "where", "routes", "longtasks", "frames", "api", "errors", "mem", "self"}
    record = {k: v for k, v in record.items() if k not in ("ts", "kind", "trace")}
    hist = [0] * (len(termlog.EDGES) + 1)
    hist[2], hist[7], hist[11] = 50, 3, 1
    assert record == {
        "schema": termlog.CLIENT_SCHEMA, "t": 1_700_000_040, "where": "window",
        "routes": {"/agent/:id": {"active_ms": 5000, "frames": 300, "frames_over_50": 4, "frames_over_200": 1, "frame_max_ms": 340}},
        "api": {"/api/tasks/{task_id}": {"n": 3, "ms": 90, "max": 60, "failed": 1}},
        "longtasks": {"n": 2, "max": 300, "ms": 420}, "frames": {"scroll": {"h": hist, "max": 240}}, "errors": {"js": 0, "fetch": 1},
        "mem": {"heap": 1000, "heap_limit": 9000, "app_kb": 70}, "self": {"ms": 1.5, "events": 0},
    }


def test_a_forged_row_brings_no_word_into_a_client_record(client, told) -> None:
    """Every name and every value a row can have, replaced by a word."""
    forged = {SECRET: 1, "n": SECRET, "max": SECRET, "h": [SECRET, 2]}
    _send(client, _row(where=SECRET, src=SECRET, routes={SECRET: {"frames": 1}, "/kanban": forged}, api={f"/api/{SECRET}": {"n": 1}},
                       frames={SECRET: {"h": [1]}, "scroll": forged}, longtasks=forged, errors={SECRET: 1, "js": SECRET},
                       mem={SECRET: 1, "heap": SECRET}, self={SECRET: 2, "ms": 1}, fetch={SECRET: 1}))
    [record] = told()
    assert "where" not in record and record["routes"] == {"other": {"frames": 1}} and record["self"] == {"ms": 1}
    assert SECRET not in json.dumps(record) and "alpha" not in json.dumps(record)


def test_a_batch_sent_again_gives_no_second_client_record(client, told) -> None:
    first, second = _page_row(), {**_page_row(), "t": 1_700_000_100}
    _send(client, first)
    _send(client, first)
    _send(client, first, second)
    assert [r["t"] for r in told()] == [first["t"], second["t"]]


def test_nothing_is_made_for_the_ultra_log_while_it_is_off(client, root, monkeypatch) -> None:
    ultralog.configure(False)
    made = []
    monkeypatch.setattr(termlog, "client_record", lambda row: made.append(row) or {})
    monkeypatch.setattr(ultralog, "emit", lambda *a, **k: made.append(a))
    _send(client, _page_row())
    assert made == [] and len(_kept(root)) == 1


def test_no_client_record_with_the_terminal_log_off(client, told) -> None:
    client.post("/api/terminal/log/mode", json={"mode": "off"})
    _send(client, _page_row())
    assert told() == []


def test_the_diagnostics_reports_hold_no_client_record(client, told, tmp_path, monkeypatch) -> None:
    """The health text tells the ultra-log's size, and its history tells requests: neither takes this record."""
    monkeypatch.setattr(ultralog, "directory", lambda: tmp_path / "ultralog")
    _send(client, _page_row())
    assert len(told()) == 1
    for path in ("/api/logs/text", "/api/logs", "/api/logs/ultra"):
        text = client.get(path).text
        assert SECRET not in text and "frames_over_50" not in text


def test_a_page_without_a_terminal_is_not_in_the_terminals_day(client, root) -> None:
    _send(client, _row())
    alone = client.get("/api/terminal/log/summary").json()
    _send(client, {**_page_row(terminal=False), "t": int(time.time() // 60 * 60)})
    both = client.get("/api/terminal/log/summary").json()
    assert len(_kept(root)) == 2
    assert (both["totals"], both["hours"], both["findings"], both["mem"]) == (alone["totals"], alone["hours"], alone["findings"], alone["mem"])
