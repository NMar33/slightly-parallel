from __future__ import annotations

import gzip
import json
import logging
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from backend import cpuprofile, ultralog


def test_opt_in_preserves_earlier_segments_and_reports_request_percentiles(tmp_path):
    root = tmp_path / "ultralog"
    assert not ultralog.status(root)["enabled"]
    assert not root.exists()
    for i in range(3):
        with ultralog.Recorder(root, segment_bytes=220) as recorder:
            recorder.emit("request", route="/api/terminal/tabs", method="GET", status=200, ms=(i + 1) * 10)
            recorder.emit("process_table", ms=2)
    segments = list(root.glob("*.jsonl.gz"))
    assert len(segments) >= 3
    assert all(gzip.decompress(path.read_bytes()).endswith(b"\n") for path in segments)
    report = ultralog.request_stats(root, 0, float("inf"))
    assert report["paths"] == [{
        "path": "GET /api/terminal/tabs", "n": 3, "p50_ms": 20, "p95_ms": 30, "max_ms": 30,
    }]
    assert report["slowest"][0]["ms"] == 30
    stats = ultralog.status(root)
    assert stats["first_ts"] <= stats["last_ts"] and stats["bytes"] > 0


def test_debug_and_process_telemetry_retain_no_subprocess_arguments(tmp_path):
    import subprocess

    with ultralog.Recorder(tmp_path) as recorder:
        with ultralog.configured(recorder):
            logging.getLogger("sp.test.ultralog").debug("test DEBUG")
            subprocess.run([sys.executable, "-c", "print('private argument')"], capture_output=True, check=True)
    events = list(ultralog.read(tmp_path))
    assert any(e["kind"] == "log" and e["level"] == "DEBUG" for e in events)
    assert any(e["kind"] == "subprocess" and e.get("status") == 0 for e in events)
    assert "private argument" not in str(events)


def test_settings_switch_and_diagnostics_keep_request_breakdowns(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from backend.server import create_app

    logs = tmp_path / "logs"
    data = tmp_path / "data"
    monkeypatch.setenv("SP_LOG_DIR", str(logs))
    with TestClient(create_app(data_root=data, watch=False, run_monitor=False)) as client:
        assert client.get("/api/logs/ultra").json()["archive"]["enabled"] is False
        assert not (logs / "ultralog").exists()
        assert client.post("/api/settings", json={"values": {ultralog.KEY: True}}).is_success
        assert client.get("/api/logs/text").is_success
        assert client.get("/api/logs").json()["summary"]["ultra_log"]["enabled"]
        assert client.post("/api/settings", json={"values": {ultralog.KEY: False}}).is_success
        report = client.get("/api/logs/ultra").json()
        assert report["archive"]["enabled"] is False
        assert report["archive"]["segments"] >= 1
        request = next(row for row in report["slowest"] if row["route"] == "/api/logs/text")
        assert request["trace"] and request["dispatch_ms"] >= 0
        assert request["view_hold_ms"] >= 0 and request["file_lock_wait_ms"] >= 0


def test_what_is_told_while_the_first_lines_are_written_is_in_the_same_file(tmp_path, monkeypatch):
    """The stop comes while the writer is busy with its first lines, and more wait in the queue: one file holds them all."""
    from threading import Event

    written, go_on, plain = Event(), Event(), ultralog.Recorder._append

    def held(self, batch, payload):
        plain(self, batch, payload)
        if not written.is_set():
            written.set()
            assert go_on.wait(10)
    monkeypatch.setattr(ultralog.Recorder, "_append", held)
    recorder = ultralog.Recorder(tmp_path)
    recorder.emit("log", n=1)
    assert written.wait(10)
    recorder.emit("log", n=2)
    recorder.emit("log", n=3)
    recorder.stop.set()
    go_on.set()
    recorder.close()
    assert [row["n"] for row in ultralog.read(tmp_path)] == [1, 2, 3]
    assert len([path for path in tmp_path.rglob("segment-*") if not path.name.endswith(".lock")]) == 1


def test_hook_spool_is_flushed_into_archive(tmp_path):
    import json

    spool = tmp_path / "hook-spool"
    spool.mkdir()
    event = {"kind": "hook", "ts": 2, "tool": "codex", "ms": 12}
    (spool / "event.json").write_text(json.dumps(event), encoding="utf-8")
    with ultralog.Recorder(tmp_path):
        pass
    assert list(ultralog.read(tmp_path)) == [event]
    assert not list(spool.glob("*.json"))


def test_restarting_after_a_kill_before_spool_removal_does_not_duplicate_the_event(tmp_path):
    root = tmp_path / "ultralog"
    source = root / "hook-spool/event.json"
    source.parent.mkdir(parents=True)
    event = {"kind": "hook", "ts": 2, "tool": "codex", "ms": 12}
    source.write_text(json.dumps(event), encoding="utf-8")
    ready = tmp_path / "flushed-before-spool-removal"
    interrupted = """
import sys
from pathlib import Path
from threading import Event

from backend import ultralog

root, source, ready = map(Path, sys.argv[1:])
unlink = Path.unlink


def before_remove(path, *args, **kwargs):
    if path == source:
        ready.touch()
        sys.stdin.buffer.read()
        raise AssertionError("interrupted spool cleaner was released")
    return unlink(path, *args, **kwargs)


Path.unlink = before_remove
recorder = ultralog.Recorder(root)
Event().wait()
"""
    command = [sys.executable, "-c", interrupted, str(root), str(source), str(ready)]
    with subprocess.Popen(command, cwd=Path(__file__).resolve().parents[1], stdin=subprocess.PIPE) as process:
        try:
            deadline = time.monotonic() + 15
            while process.poll() is None and not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert process.poll() is None and ready.exists()
            assert list(ultralog.read(root)) == [event]
            assert source.exists()
        finally:
            process.kill()
            process.communicate(timeout=10)

    with ultralog.Recorder(root):
        pass
    assert list(ultralog.read(root)) == [event]
    assert not source.exists()


def test_interrupted_multi_file_spool_append_truncates_partial_slice_without_duplicating_first_event(
    tmp_path,
):
    root = tmp_path / "ultralog"
    spool = root / "hook-spool"
    spool.mkdir(parents=True)
    ev_a = {"kind": "hook", "ts": 10, "tool": "codex", "ms": 11}
    ev_b = {"kind": "hook", "ts": 20, "tool": "claude", "ms": 22}
    (spool / "01-a.json").write_text(json.dumps(ev_a), encoding="utf-8")
    (spool / "02-b.json").write_text(json.dumps(ev_b), encoding="utf-8")
    ready = tmp_path / "partial-spool-append"
    interrupted = """
import os
import sys
from pathlib import Path
from threading import Event

from backend import ultralog

root, ready = map(Path, sys.argv[1:])
real_fdopen = os.fdopen


class HalfBatchStream:
    def __init__(self, stream):
        self.stream = stream

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.stream.close()

    def __getattr__(self, key):
        return getattr(self.stream, key)

    def write(self, data):
        raw = bytes(data)
        nl = raw.find(b"\\n")
        assert nl > 0
        cut = nl + 1 + max(1, (len(raw) - nl - 1) // 2)
        self.stream.write(raw[:cut])
        os.fsync(self.stream.fileno())
        ready.touch()
        sys.stdin.buffer.read()
        raise AssertionError("interrupted spool writer was released")


def patched_fdopen(fd, mode="r", *args, **kwargs):
    stream = real_fdopen(fd, mode, *args, **kwargs)
    if mode == "ab":
        return HalfBatchStream(stream)
    return stream


os.fdopen = patched_fdopen
recorder = ultralog.Recorder(root)
Event().wait()
"""
    command = [sys.executable, "-c", interrupted, str(root), str(ready)]
    with subprocess.Popen(command, cwd=Path(__file__).resolve().parents[1], stdin=subprocess.PIPE) as process:
        try:
            deadline = time.monotonic() + 15
            while process.poll() is None and not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert process.poll() is None and ready.exists()
            assert list(ultralog.read(root)) == [ev_a]
        finally:
            process.kill()
            process.communicate(timeout=10)

    with ultralog.Recorder(root):
        pass
    assert list(ultralog.read(root)) == [ev_a, ev_b]
    assert not list(spool.glob("*.json"))


def test_inflight_spool_marker_stays_on_recovery_oserror_until_retry_succeeds(
    tmp_path, monkeypatch,
):
    import pytest

    root = tmp_path / "ultralog"
    spool = root / "hook-spool"
    spool.mkdir(parents=True)
    ev_a = {"kind": "hook", "ts": 10, "tool": "codex", "ms": 11}
    ev_b = {"kind": "hook", "ts": 20, "tool": "claude", "ms": 22}
    (spool / "01-a.json").write_text(json.dumps(ev_a), encoding="utf-8")
    (spool / "02-b.json").write_text(json.dumps(ev_b), encoding="utf-8")

    rec = object.__new__(ultralog.Recorder)
    rec.root = root
    rec._old_segments = []
    seg = root / "segment-20261210T000000Z-99999999-deadbeef.jsonl"
    raw_a = (json.dumps(ev_a) + "\n").encode("utf-8")
    raw_b = (json.dumps(ev_b) + "\n").encode("utf-8")
    # Simulate partial spool write: all of ev_a + half of ev_b landed before death.
    seg.write_bytes(raw_a + raw_b[: len(raw_b) // 2])
    full_payload = raw_a + raw_b
    rec._write_inflight({
        "durable": [],
        "segment": seg.name,
        "offset": 0,
        "end": len(full_payload),
        "sha256": ultralog.hashlib.sha256(full_payload).hexdigest(),
        "files": ["01-a.json", "02-b.json"],
    })
    marker = rec._inflight_path()

    # Step 1: OSError reading marker leaves marker intact.
    real_read_text = Path.read_text

    def fail_marker_read(self: Path, *args, **kwargs):
        if self == marker:
            raise OSError("simulated marker read error")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail_marker_read)
    with pytest.raises(OSError, match="simulated marker read error"):
        rec._recover_inflight_spool()
    monkeypatch.undo()
    assert marker.exists() and seg.exists()

    # Step 2: OSError unlinking/truncating partial segment also leaves marker intact.
    real_unlink = Path.unlink

    def fail_seg_unlink(self: Path, *args, **kwargs):
        if self == seg:
            raise OSError("simulated segment rollback error")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_seg_unlink)
    with pytest.raises(OSError, match="simulated segment rollback error"):
        rec._recover_inflight_spool()
    monkeypatch.undo()
    assert marker.exists() and seg.exists()

    # Step 3: Clean Recorder restart recovers using the preserved marker without duplicating ev_a.
    with ultralog.Recorder(root):
        pass
    assert list(ultralog.read(root)) == [ev_a, ev_b]
    assert not marker.exists()
    assert not list(spool.glob("*.json"))

    # Step 4: A marker locked by another live process is never touched or truncated by a sibling Recorder.
    live_seg = root / f"segment-20261210T010000.000000Z-{sys.maxsize % 100000}-{'a' * 32}.jsonl"
    live_bytes = (json.dumps({"kind": "live", "ts": 99}) + "\n").encode("utf-8")
    live_seg.write_bytes(live_bytes)
    live_marker = root / f".spool-inflight-{sys.maxsize % 100000}-{'b' * 32}"
    live_marker.write_text(json.dumps({
        "durable": [], "segment": live_seg.name, "offset": 0, "end": len(live_bytes) + 50,
        "sha256": "0" * 64, "files": [],
    }), encoding="utf-8")
    held_ready = tmp_path / "live-lock-held"
    hold_script = """
import sys
from pathlib import Path
from backend.hookshared import lock_file

lock_path, ready = Path(sys.argv[1]), Path(sys.argv[2])
with lock_file(lock_path, mode="a", timeout_s=0.0) as (_, held):
    assert held
    ready.touch()
    sys.stdin.buffer.read()
"""
    holder = subprocess.Popen(
        [sys.executable, "-c", hold_script, str(root / f"{live_marker.name}.lock"), str(held_ready)],
        cwd=Path(__file__).resolve().parents[1],
        stdin=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 10
        while holder.poll() is None and not held_ready.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert holder.poll() is None and held_ready.exists()
        with ultralog.Recorder(root):
            pass
        assert live_marker.exists()
        assert live_seg.exists() and not Path(str(live_seg) + ".gz").exists()
        assert live_seg.read_bytes() == live_bytes
    finally:
        holder.kill()
        holder.communicate(timeout=10)
    live_marker.unlink(missing_ok=True)
    (root / f"{live_marker.name}.lock").unlink(missing_ok=True)
    live_seg.unlink(missing_ok=True)


def test_same_process_restart_and_reused_pid_recover_partial_spool_without_duplicating_or_leaking(
    tmp_path, monkeypatch,
):
    import errno
    import os

    # Case 1: Recorder(root) fails mid-_append with ENOSPC in this process and closes;
    # the next Recorder(root) in the SAME os.getpid() rolls back and replays once ([10, 20]).
    root1 = tmp_path / "same-process"
    spool1 = root1 / "hook-spool"
    spool1.mkdir(parents=True)
    ev_a = {"kind": "hook", "ts": 10, "tool": "codex", "ms": 11}
    ev_b = {"kind": "hook", "ts": 20, "tool": "claude", "ms": 22}
    (spool1 / "01-a.json").write_text(json.dumps(ev_a), encoding="utf-8")
    (spool1 / "02-b.json").write_text(json.dumps(ev_b), encoding="utf-8")

    real_fdopen = os.fdopen
    wrote_half = False
    rec1_holder: list[ultralog.Recorder] = []

    class EnospcStream:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.stream.close()

        def __getattr__(self, key):
            return getattr(self.stream, key)

        def write(self, data):
            nonlocal wrote_half
            if not wrote_half:
                raw = bytes(data)
                nl = raw.find(b"\n")
                assert nl > 0
                cut = nl + 1 + max(1, (len(raw) - nl - 1) // 2)
                self.stream.write(raw[:cut])
                self.stream.flush()
                wrote_half = True
                if rec1_holder:
                    rec1_holder[0].stop.set()
            raise OSError(errno.ENOSPC, "simulated disk full")

        def truncate(self, *_args, **_kwargs):
            raise OSError(errno.ENOSPC, "simulated disk full on truncate")

    def enospc_fdopen(fd, mode="r", *args, **kwargs):
        stream = real_fdopen(fd, mode, *args, **kwargs)
        if mode == "ab":
            return EnospcStream(stream)
        return stream

    monkeypatch.setattr(os, "fdopen", enospc_fdopen)
    rec1 = ultralog.Recorder(root1)
    rec1_holder.append(rec1)
    try:
        deadline = time.monotonic() + 10
        while not rec1.error and time.monotonic() < deadline:
            time.sleep(0.01)
        assert "simulated disk full" in rec1.error
    finally:
        rec1.close()
    monkeypatch.undo()

    assert list(root1.glob(f".spool-inflight-{os.getpid()}-*"))
    assert list(root1.glob(f"segment-*-{os.getpid()}-*.jsonl"))
    assert [row["ts"] for row in ultralog.read(root1)] == [10]

    with ultralog.Recorder(root1):
        pass
    assert [row["ts"] for row in ultralog.read(root1)] == [10, 20]
    assert not list(spool1.glob("*.json"))
    assert not list(root1.glob(".spool-inflight*"))
    assert not list(root1.glob("segment-*.jsonl"))
    assert not list(root1.glob(".*.lock"))

    # Case 2a: Dead marker + dead offset==0 half-written segment carrying CURRENT os.getpid()
    # (container PID 1 restart / OS PID reuse) does not yield [10, 20, 10] or leak files.
    root2 = tmp_path / "reused-pid-zero-offset"
    spool2 = root2 / "hook-spool"
    spool2.mkdir(parents=True)
    (spool2 / "01-a.json").write_text(json.dumps(ev_a), encoding="utf-8")
    (spool2 / "02-b.json").write_text(json.dumps(ev_b), encoding="utf-8")
    raw_a = (json.dumps(ev_a) + "\n").encode("utf-8")
    raw_b = (json.dumps(ev_b) + "\n").encode("utf-8")
    full_ab = raw_a + raw_b
    pid = os.getpid()
    dead_seg = root2 / f"segment-20991210T010000.000000Z-{pid}-{'a' * 32}.jsonl"
    dead_seg.write_bytes(raw_a + raw_b[: len(raw_b) // 2])
    (root2 / f".{dead_seg.name}.lock").write_text("", encoding="utf-8")
    dead_marker = root2 / f".spool-inflight-{pid}-{'b' * 32}"
    dead_marker.write_text(json.dumps({
        "durable": [], "segment": dead_seg.name, "offset": 0, "end": len(full_ab),
        "sha256": ultralog.hashlib.sha256(full_ab).hexdigest(), "files": ["01-a.json", "02-b.json"],
    }), encoding="utf-8")
    (root2 / f"{dead_marker.name}.lock").write_text("", encoding="utf-8")

    with ultralog.Recorder(root2):
        pass
    assert [row["ts"] for row in ultralog.read(root2)] == [10, 20]
    assert not list(spool2.glob("*.json"))
    assert not list(root2.glob(".spool-inflight*"))
    assert not list(root2.glob("segment-*.jsonl"))
    assert not list(root2.glob(".*.lock"))

    # Case 2b: Dead marker + dead offset>0 segment carrying CURRENT os.getpid() truncates
    # uncommitted tail back to offset AND seals the remaining valid prefix via _orphans().
    root3 = tmp_path / "reused-pid-nonzero-offset"
    spool3 = root3 / "hook-spool"
    spool3.mkdir(parents=True)
    ev_0 = {"kind": "request", "ts": 5, "ms": 3}
    raw_0 = (json.dumps(ev_0) + "\n").encode("utf-8")
    (spool3 / "01-a.json").write_text(json.dumps(ev_a), encoding="utf-8")
    (spool3 / "02-b.json").write_text(json.dumps(ev_b), encoding="utf-8")
    dead_seg3 = root3 / f"segment-19700101T000005.000000Z-{pid}-{'c' * 32}.jsonl"
    dead_seg3.write_bytes(raw_0 + raw_a + raw_b[: len(raw_b) // 2])
    (root3 / f".{dead_seg3.name}.lock").write_text("", encoding="utf-8")
    dead_marker3 = root3 / f".spool-inflight-{pid}-{'d' * 32}"
    dead_marker3.write_text(json.dumps({
        "durable": [], "segment": dead_seg3.name, "offset": len(raw_0), "end": len(raw_0) + len(full_ab),
        "sha256": ultralog.hashlib.sha256(full_ab).hexdigest(), "files": ["01-a.json", "02-b.json"],
    }), encoding="utf-8")
    (root3 / f"{dead_marker3.name}.lock").write_text("", encoding="utf-8")

    with ultralog.Recorder(root3):
        pass
    assert [row["ts"] for row in ultralog.read(root3)] == [5, 10, 20]
    assert Path(str(dead_seg3) + ".gz").is_file()
    assert not list(spool3.glob("*.json"))
    assert not list(root3.glob(".spool-inflight*"))
    assert not list(root3.glob("segment-*.jsonl"))
    assert not list(root3.glob(".*.lock"))


def test_ultralog_refuses_to_truncate_past_marker_end_and_keeps_confirmed_records_across_large_tails(tmp_path):
    for tail_len in (1_000_000, 2_000_010, 5_000_000):
        root = tmp_path / f"over-end-{tail_len}"
        root.mkdir(parents=True)
        confirmed = [json.dumps({"kind": "request", "ts": i + 1, "ms": 2}).encode("utf-8") + b"\n" for i in range(50)]
        head = b"".join(confirmed)
        seg = root / f"segment-19700101T000001.000000Z-99999999-{'e' * 32}.jsonl"
        payload = head + b"\x00" * tail_len
        seg.write_bytes(payload)
        marker = root / f".spool-inflight-99999999-{'f' * 32}"
        marker.write_text(json.dumps({
            "durable": [],
            "segment": seg.name,
            "start": len(head),
            "offset": len(head),
            "end": len(head) + 128,
            "sha256": "0" * 64,
            "files": [],
        }), encoding="utf-8")
        with ultralog.Recorder(root) as recorder:
            pass
        assert seg.read_bytes() == payload
        assert marker.exists()
        assert "refused to truncate" in recorder.error
        assert [row["ts"] for row in ultralog.read(root)] == list(range(1, 51))


def test_process_death_keeps_synced_open_segment(tmp_path):
    import os
    import subprocess
    import time
    from pathlib import Path

    src = Path(ultralog.__file__).resolve().parents[1]
    statement = (
        "import time; from pathlib import Path; from backend.ultralog import Recorder; "
        "import sys; recorder = Recorder(Path(sys.argv[1])); recorder.emit('probe', data='synced'); "
        "time.sleep(30)"
    )
    with subprocess.Popen([sys.executable, "-c", statement, str(tmp_path)],
                          env={**os.environ, "PYTHONPATH": str(src)}) as child:
        try:
            until = time.monotonic() + 8
            while time.monotonic() < until and not list(ultralog.read(tmp_path)):
                time.sleep(0.05)
            assert [row["data"] for row in ultralog.read(tmp_path)] == ["synced"]
        finally:
            child.kill()
            child.wait(timeout=5)
    assert list(tmp_path.glob("*.jsonl"))
    with ultralog.Recorder(tmp_path):
        pass
    assert list(tmp_path.glob("*.jsonl.gz"))
    assert [row["data"] for row in ultralog.read(tmp_path)] == ["synced"]


def test_damaged_hook_spool_keeps_bad_file_and_preserves_healthy_neighbor(tmp_path):
    import json

    spool = tmp_path / "hook-spool"
    spool.mkdir()
    bad = spool / "01-partial.json"
    bad.write_text('{"kind":', encoding="utf-8")
    good = spool / "02-complete.json"
    event = {"kind": "hook", "ts": 2, "tool": "codex", "ms": 12}
    good.write_text(json.dumps(event), encoding="utf-8")
    with ultralog.Recorder(tmp_path) as recorder:
        pass
    assert list(ultralog.read(tmp_path)) == [event]
    assert bad.read_text(encoding="utf-8") == '{"kind":'
    assert not good.exists()
    assert "01-partial.json" in recorder.error


def test_git_telemetry_keeps_project_code_and_private_fallback_labels(tmp_path, monkeypatch):
    import csv
    import subprocess
    from datetime import datetime

    from backend import gitwork
    from tests.conftest import git_repo
    from tests.test_commit_tasks import _commit

    data = tmp_path / "private-data-root"
    logs = tmp_path / "private-log-dir"
    known = git_repo(tmp_path / "private-known-repo")
    unknown = git_repo(tmp_path / "private-unregistered-repo")
    another = git_repo(tmp_path / "private-another-repo")
    subdir = known / "private-subdir"
    subdir.mkdir()
    data.mkdir()
    with (data / "integrations.csv").open("w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows([
            ("project", "path"), ("ALPHA", known), ("EMPTY", ""), ("RELATIVE", "  .  "),
        ])
    _commit(known, "a.txt", "fixture", datetime.now(), tmp_path)
    assert len(gitwork.commits(known)) == 1
    monkeypatch.setenv("SP_LOG_DIR", str(logs))
    monkeypatch.chdir(known)
    assert ultralog._git_projects(data) == {known.resolve(): "ALPHA"}
    monkeypatch.setenv("PRIVATE_GIT_CONFIG", "private-environment-value")
    ultralog.configure(True, data_root=data)
    try:
        commands = [
            (["git", "-c", "user.name=private-config-value", "log", "-1", "--format=format:private-format"], known),
            (["git", "-C", str(subdir), "--literal-pathspecs", "rev-parse", "--show-toplevel"], None),
            (["git", "rev-parse", "--show-toplevel"], unknown),
            (["git", "rev-parse", "--show-toplevel"], unknown),
            (["git", "rev-parse", "--show-toplevel"], another),
            (["git", "rev-parse", "--show-toplevel"], None),
            (["git", "--no-pager", "rev-parse", "--show-toplevel"], None),
            (["git", "-P", "rev-parse", "--show-toplevel"], None),
            (["git", "-p", "rev-parse", "--show-toplevel"], None),
            (["git", "--config-env=user.name=PRIVATE_GIT_CONFIG", "rev-parse", "--show-toplevel"], None),
            (["git", "private-unknown-subcommand"], another),
            (["git", "private-unknown-subcommand"], known),
        ]
        for i, (argv, cwd) in enumerate(commands):
            trace = ultralog.trace_id.set(str(i))
            try:
                subprocess.run(argv, cwd=cwd, capture_output=True, check=i < len(commands) - 2)
            finally:
                ultralog.trace_id.reset(trace)
    finally:
        ultralog.configure(False)

    events = [row for row in ultralog.read(logs / "ultralog") if row["kind"] == "subprocess"]
    spawn = [row for row in events if row["phase"] == "spawn"]
    exits = [row for row in events if row["phase"] == "exit"]
    git_fields = ("git_subcommand", "git_repo", "git_history_size")
    assert len(spawn) == len(exits) == len(commands)
    for spawned, ended in zip(spawn, exits):
        assert {key: spawned.get(key) for key in git_fields} == {key: ended.get(key) for key in git_fields}
    assert exits[0]["git_subcommand"] == "log"
    assert exits[0]["git_repo"] == exits[1]["git_repo"] == "ALPHA"
    assert exits[0]["git_history_size"] == "small"
    assert "git_history_size" not in exits[1]
    assert exits[2]["git_repo"] == exits[3]["git_repo"] != exits[4]["git_repo"]
    assert exits[2]["git_repo"].startswith("repo-")
    assert "git_history_size" not in exits[2]
    assert exits[5]["git_repo"] == "ALPHA"
    expected = {key: exits[5][key] for key in git_fields}
    assert all({key: row.get(key) for key in git_fields} == expected for row in exits[6:10])
    assert exits[10]["git_subcommand"] == exits[11]["git_subcommand"] == "unknown"
    assert exits[10]["git_repo"] == exits[4]["git_repo"]
    assert exits[11]["git_repo"] == "ALPHA"
    assert "private-" not in str(events)
    assert "PRIVATE_GIT_CONFIG" not in str(events)


def test_git_process_does_not_depend_on_metadata_lookup(tmp_path, monkeypatch):
    import subprocess
    from concurrent.futures import ThreadPoolExecutor

    from backend import gitwork
    from tests.conftest import git_repo

    repo = git_repo(tmp_path / "repo")

    def child():
        return subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=repo,
                              capture_output=True, text=True, check=True).stdout.rstrip("\r\n")

    with ultralog.Recorder(tmp_path / "archive") as recorder, ultralog.configured(recorder):
        with ThreadPoolExecutor(1) as executor:
            with gitwork._log_lock:
                assert repo.samefile(executor.submit(child).result(timeout=5))

        def fail(_repo):
            raise RuntimeError("telemetry lookup failed")

        monkeypatch.setattr(gitwork, "cached_history_count", fail)
        assert repo.samefile(child())


def test_registered_git_folder_labels_only_the_exact_directory(tmp_path, monkeypatch):
    import csv
    import subprocess

    from tests.conftest import git_repo

    # Windows normalizes a trailing space in a directory name.
    registered_name = "project-known" if sys.platform == "win32" else "project "
    known = git_repo(tmp_path / registered_name)
    sibling = git_repo(tmp_path / "project")
    with (tmp_path / "integrations.csv").open("w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows([("project", "path"), ("ALPHA", known)])

    logs = tmp_path / "logs"
    monkeypatch.setenv("SP_LOG_DIR", str(logs))
    ultralog.configure(True, data_root=tmp_path)
    try:
        for cwd in (known, sibling):
            subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd, capture_output=True, check=True)
    finally:
        ultralog.configure(False)

    events = [entry for entry in ultralog.read(logs / "ultralog")
              if entry["kind"] == "subprocess" and entry["phase"] == "exit"]
    registered, unregistered = (entry["git_repo"] for entry in events)
    assert registered == "ALPHA"
    assert unregistered.startswith("repo-")


def test_a_stop_waits_for_the_writer_as_long_as_it_was_told(tmp_path, monkeypatch):
    recorder, waited = ultralog.Recorder(tmp_path), []
    writer = recorder._worker
    monkeypatch.setattr(recorder, "_worker", SimpleNamespace(join=lambda timeout: waited.append(timeout)))
    clock = SimpleNamespace(s=100.0)

    def profile_ends(timeout_s: float) -> None:
        waited.append(timeout_s)
        clock.s += 0.5

    class Time:
        """The clock of the stop stands still but for what the profile takes."""
        monotonic = staticmethod(lambda: clock.s)

        def __getattr__(self, name: str):
            return getattr(time, name)

    monkeypatch.setattr(cpuprofile, "stop", profile_ends)
    monkeypatch.setattr(ultralog, "time", Time())
    for given in (1.5, 0.3):
        with ultralog.configured(recorder):
            ultralog.shutdown(given)
    writer.join(30)
    assert waited == [1.5, 1.0, 0.3, 0.1] and not writer.is_alive(), "the profile, then the writer with what is left"
