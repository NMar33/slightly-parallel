import json
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(SCRIPTS / "perf"), str(SCRIPTS)]
import daily


def report():
    return {"violations": [], "missing": [], "timings_ms": {"cold_tabs": 100.0}, "comparison_key": {"fixture": 1}}


@pytest.mark.parametrize(("previous", "candidate", "outcome"), [
    ([], 100, "not proven"), ([100, 95, 98], 105, "green"),
    ([100, 95, 98], 150, "not proven"), ([100, 140, 65], 100, "not proven"),
])
def test_unpaired_timing(previous, candidate, outcome):
    data = report()
    data["timings_ms"]["cold_tabs"] = candidate
    history = [{"cold_tabs": value} for value in previous]
    assert daily.assess(data, history)[0] == outcome


def test_missing_and_wrong_payload():
    data = report()
    data["missing"].append("no sampled response")
    assert daily.assess(data, [data["timings_ms"]] * 3)[0] == "incomplete"
    data["violations"].append("reader acquired a writer lock")
    assert daily.assess(data, [data["timings_ms"]] * 3)[0] == "red"


def test_history_rejects_foreign_or_incomplete_results(tmp_path):
    for i, (key, result) in enumerate([(1, "incomplete"), (1, "red"), (2, "green"), (1, "not proven")]):
        data = report()
        data.update(comparison_key={"fixture": key}, outcome=result, baseline_eligible=result == "not proven")
        directory = tmp_path / "runs" / "2026-12-03" / "daily" / str(i)
        directory.mkdir(parents=True)
        (directory / "result.json").write_text(json.dumps(data))
    assert daily.history(tmp_path, {"fixture": 1}) == [{"cold_tabs": 100.0}]


def test_operator_report_includes_coverage_resources_and_waits():
    data = report()
    data.update(operations={"sessions": 3}, planned={"sessions": 5},
                resources={"phases": {"during": {"rss_bytes": {"max": 32 * 2**20}}}},
                ultra={"request_metrics": {"view_wait_ms": {"max": 27_000}}})
    metrics = daily.metrics_line(data)
    assert "3/5" in metrics and "32.0 MiB" in metrics and "27000.0 ms" in metrics


@pytest.mark.parametrize(("cold_route", "complete", "extra_tabs", "eligible"), [
    ("/api/health", True, False, False),
    ("/api/terminal/tabs", False, False, False),
    ("/api/terminal/tabs", True, True, False),
    ("/api/terminal/tabs", True, False, True),
])
def test_server_records_must_match_client_counts_before_baseline(
    tmp_path, monkeypatch, cold_route, complete, extra_tabs, eligible,
):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    import os

    ultra = tmp_path / "ultralog"
    ultra.mkdir()
    segment = ultra / f"segment-20261204T000000.000000Z-1-{'a' * 32}.jsonl"
    requests = [("/api/terminal/tabs", True), ("/api/terminal/sessions", True), (cold_route, complete)]
    if extra_tabs:
        requests.append(("/api/terminal/tabs", True))
    rows = [
        {"kind": "request", "ts": 60, "method": "GET", "route": route, "status": 200,
         "complete": finished, "ms": 10, "view_wait_ms": 0, "view_hold_ms": 0,
         "file_lock_wait_ms": 0, "dispatch_ms": 0, "sql_rows": 0}
        for route, finished in requests
    ]
    rows.extend({"kind": "log", "ts": 60, "message": message} for message in (
        "git logs warm: 1 repositories", "task statistics warm", "views rebuilt: projects=1 tables=11",
    ))
    segment.write_text("".join(json.dumps(row) + "\n" for row in rows))

    @asynccontextmanager
    async def fixture(*_args):
        yield SimpleNamespace(
            process=SimpleNamespace(pid=os.getpid()), ultra=ultra,
            api=None, base=None, data=None, plain_ids=[], expected_links={},
            collect_startup=lambda: dict.fromkeys(daily.STARTUP_FIELDS, 100.0),
        )

    async def workload(*_args, **_kwargs):
        completed = dict.fromkeys(("tabs", "sessions", "chat_append", "task_edit"), 1)
        return {"totals": {"completed": completed, "planned": completed,
                           "latency_ms": {"tabs": {"p95": 100}, "sessions": {"p95": 100}}},
                "violations": [], "missing": []}

    monkeypatch.setenv("VERIFY_HUB_SLOT", "test")
    monkeypatch.setattr(daily, "state_directory", lambda _name: tmp_path)
    monkeypatch.setattr(daily, "revision", lambda _root: "test sha")
    monkeypatch.setattr(daily, "comparison_key", lambda *_args: {"fixture": 1})
    monkeypatch.setattr(daily, "guard_checks", lambda *_args: None)
    monkeypatch.setattr(daily.daily_fixture, "fixture", fixture)
    monkeypatch.setattr(daily.daily_workload, "measure", workload)

    result = daily.measure(period="2026-12-03", attempt_id=1)
    data = json.loads(Path(result["evidence"]).read_text())
    if not eligible:
        assert result["outcome"] == "incomplete"
        assert "GET /api/terminal/tabs" in result["reason"]
        assert not data["baseline_eligible"]
        assert daily.history(tmp_path, data["comparison_key"]) == []
    else:
        assert result["outcome"] == "not proven"
        assert data["baseline_eligible"]
        assert daily.history(tmp_path, data["comparison_key"]) == [data["timings_ms"]]
