import gzip
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "perf"))
from daily_samples import ResourceSampler, summarize_ultra


def segment(root, index):
    return root / f"segment-20261204T000000.00000{index}Z-42-{'a' * 32}.jsonl"


def test_summary_keeps_zero_waits_and_tracks_missing_fields(tmp_path):
    directory = tmp_path / "ultralog"
    directory.mkdir()
    rows = [
        {"kind": "request", "ts": 0, "route": "/api/terminal/tabs", "ms": 8,
         "view_wait_ms": 0, "view_hold_ms": 1, "file_lock_wait_ms": 0, "sql_rows": 6},
        {"kind": "request", "ts": 60, "route": "/api/terminal/tabs", "ms": 5,
         "view_wait_ms": 0, "view_hold_ms": 0, "dispatch_ms": 0, "file_lock_wait_ms": 0, "sql_rows": 0},
        {"kind": "log", "ts": 60, "message": "views rebuilt: projects=1 tables=0 view_mtime=1.000"},
        {"kind": "log", "ts": 60, "message": "views rebuilt: projects=1 tables=11 view_mtime=1.000"},
        {"kind": "log", "ts": 1, "message": "git logs warm: 1 repositories"},
        {"kind": "log", "ts": 2, "message": "task statistics warm"},
        {"kind": "subprocess", "ts": 3, "private": "irrelevant"},
    ]
    with gzip.open(str(segment(directory, 1)) + ".gz", "wt") as handle:
        handle.writelines(json.dumps(row) + "\n" for row in rows)
    segment(directory, 2).write_bytes(b"bad\npartial")
    raw, minutes = tmp_path / "raw.jsonl", tmp_path / "minutes.jsonl"
    report = summarize_ultra(directory, raw, minutes_path=minutes)
    assert report["requests"] == 2
    assert report["rebuilds"] == {"total": 2, "zero_tables": 1, "unknown_tables": 0}
    assert report["startup"]["git"]["ts"] == 1
    assert report["startup"]["analytics"]["ts"] == 2
    assert report["invalid_records"] == 2
    assert "request.dispatch_ms" in report["missing"]
    assert len(raw.read_text().splitlines()) == 6
    one, two = map(json.loads, minutes.read_text().splitlines())
    assert one["requests_by_route"]["/api/terminal/tabs"]["view_wait_ms"]["max"] == 0
    assert one["requests_by_route"]["/api/terminal/tabs"]["dispatch_ms"]["count"] == 0
    assert two["rebuilds"]["total"] == 2


def test_missing_log_returns_explicit_evidence_gap(tmp_path):
    report = summarize_ultra(tmp_path / "absent", tmp_path / "raw.jsonl")
    assert {"ultralog.segments", "request", "rebuild", "startup.git", "startup.analytics"} <= set(report["missing"])


def test_resource_sample_reports_rss_and_preserves_missing(tmp_path, monkeypatch):
    import psutil

    sampler = ResourceSampler(os.getpid(), tmp_path / "resources.jsonl")
    assert sampler.sample("before")["rss_bytes"] > 0

    def unavailable(_):
        raise psutil.AccessDenied()

    monkeypatch.setattr(psutil.Process, "memory_info", unavailable)
    assert sampler.sample("after")["rss_bytes"] is None
    report = sampler.summary()
    assert report["phases"]["before"]["rss_bytes"]["count"] == 1
    assert "after.rss_bytes" in report["missing"]
    assert len(sampler.raw_path.read_text().splitlines()) == 2


def test_sampler_context_records_workload_and_stops_worker(tmp_path):
    sampler = ResourceSampler(os.getpid(), tmp_path / "resources.jsonl", interval_s=100)
    sampler.sample("before")
    with sampler:
        pass
    sampler.sample("after")
    assert sampler.summary()["samples"] == {"before": 1, "during": 1, "after": 1}
    assert not sampler._thread.is_alive()


def test_null_dispatch_is_supported_when_another_route_measures_it(tmp_path):
    directory = tmp_path / "ultralog"
    directory.mkdir()
    request = {"kind": "request", "ts": 0, "ms": 1, "view_wait_ms": 0,
               "view_hold_ms": 0, "file_lock_wait_ms": 0, "sql_rows": 0}
    rows = [dict(request, route="/health", dispatch_ms=None),
            dict(request, route="/api/terminal/tabs", dispatch_ms=1)]
    segment(directory, 1).write_text("".join(json.dumps(row) + "\n" for row in rows))
    summary = summarize_ultra(directory, tmp_path / "raw.jsonl")
    assert "request.dispatch_ms" not in summary["missing"]
    assert summary["request_metrics"]["dispatch_ms"]["count"] == 1
