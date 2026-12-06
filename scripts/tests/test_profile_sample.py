"""Short integration of the real scratch dashboard, Git, terminal and HTTP replay."""
import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/perf"))
from profile_sample import sample, telemetry


def test_three_miniature_windows_use_real_synthetic_data(tmp_path):
    data = asyncio.run(sample(ROOT, tmp_path, at=datetime.now(), miniature=True))
    assert data["miniature"] and not data["seed"]["differences"]
    assert data["git"]["repositories"] > 0
    assert data["terminals"]["registered"] > data["terminals"]["live"] > 0
    assert list(data["windows"]) == ["cold", "ordinary", "peak"]
    assert data["windows"]["peak"]["terminal_transport"]["subscriber_count"] == 2
    for window in data["windows"].values():
        assert not window["violations"], window["violations"]
        assert not window["missing"], window["missing"]
        assert all(row["completed"] == row["planned"] for row in window["counts"].values())
        assert window["terminal_transport"]["emitted_marker_bytes"] > 0
    assert data["telemetry"]["segments"] and not data["telemetry"]["invalid_records"]



def test_publication_latency_covers_only_retained_regular_records(tmp_path):
    directory = tmp_path / "ultralog"
    directory.mkdir()
    log = directory / ("segment-20261203T000000.000000Z-0-" + "1" * 32 + ".jsonl")
    msg = "views rebuilt: projects=2 tables=3 view_mtime=1"

    def rows(path, entries):
        path.write_text("".join(json.dumps(entry) + "\n" for entry in entries), encoding="utf-8")

    rows(log, [{"ts": at, "kind": "log", "message": msg} for at in (1, 2, 11)])
    rows(tmp_path / "sp.log.1", [{"ts": 1, "msg": msg, "ms": 20}])
    rows(tmp_path / "sp.log", [{"ts": 2, "msg": msg, "ms": 30}, {"ts": 11, "msg": msg}])
    result = telemetry(directory, {"ordinary": (0, 10), "peak": (10, 20)}, 0)
    ordinary = result["windows"]["ordinary"]
    assert ordinary["publications"] == 2 and ordinary["tables"] == 6
    assert ordinary["publication_latency_ms"] == {"p50": 25, "p95": 30, "max": 30, "n": 2, "complete": True}
    peak = result["windows"]["peak"]
    assert peak["publications"] == 1
    assert peak["publication_latency_ms"]["n"] == 0 and not peak["publication_latency_ms"]["complete"]
