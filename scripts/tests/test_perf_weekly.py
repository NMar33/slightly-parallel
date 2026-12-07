import json
import sys
from pathlib import Path

PERF = Path(__file__).resolve().parents[1] / "perf"
sys.path[:0] = [str(PERF), str(PERF.parent)]
import weekly


def test_history_requires_distinct_claims_and_comparable_work(tmp_path):
    for i in range(1, 8):
        path = tmp_path / "runs" / "2026-12-04" / "weekly" / str(i)
        path.mkdir(parents=True)
        row = dict(period="2026-12-04", attempt_id=i, comparison_key={"seed": 1},
                   revision="current", outcome="not proven", baseline_eligible=i <= 4,
                   suspected=i >= 5, windows=[i])
        if i == 2:
            row["outcome"] = "incomplete"
        if i == 6:
            row["revision"] = "different"
        if i == 7:
            row["comparison_key"] = {"seed": 2}
        (path / "result.json").write_text(json.dumps(row))
    healthy, repeat = weekly.history(tmp_path, {"seed": 1}, "current", 8)
    assert healthy == [[1], [3], [4]]
    assert repeat == [5]


def test_missing_evidence_overrides_resource_signal():
    resource = {"outcome": "red", "reason": "retained readers"}
    assert weekly.verdict(resource, ["fixture size changed"], []) == ("incomplete", "fixture size changed")
    assert weekly.verdict(resource, [], ["wrong search payload"]) == ("red", "wrong search payload")


def test_losing_a_verified_transcript_is_red_in_attempt_result(tmp_path, monkeypatch):
    import asyncio
    from contextlib import asynccontextmanager
    from datetime import datetime
    from types import SimpleNamespace

    import os
    import weekly_fixture

    source = weekly_fixture.seed(tmp_path / "fixture", datetime(2026, 12, 4))
    verified = []
    cycle_started = asyncio.Event()

    async def verify(*, after_baseline=False):
        if verified:
            await asyncio.wait_for(cycle_started.wait(), timeout=1)
            source.transcript.unlink()
        result = source.verify_files(after_baseline=True) if after_baseline else source.verify_files()
        verified.append(result)
        return result

    @asynccontextmanager
    async def fixture(*_):
        yield SimpleNamespace(verify=verify, process=SimpleNamespace(pid=os.getpid()))

    async def cycle(_sample, number, **_kwargs):
        if number == 1:
            cycle_started.set()
        return {"missing": [], "violations": []}

    monkeypatch.setenv("VERIFY_HUB_SLOT", "test")
    monkeypatch.setattr(weekly, "state_directory", lambda _name: tmp_path / "state")
    monkeypatch.setattr(weekly, "comparison_key", lambda _schedule: {"test": 1})
    monkeypatch.setattr(weekly, "readers", lambda _sample: 0)
    monkeypatch.setattr(weekly.weekly_fixture, "fixture", fixture)
    monkeypatch.setattr(weekly.weekly_cycles, "run_cycle", cycle)
    result = weekly.measure(period="2026-12-04", attempt_id=1, warmup_s=0.08, work_s=0.03,
                            rest_s=0.04, interval_s=0.01, cycles=1)
    assert len(verified) == 1
    assert result["outcome"] == "red"
    saved = json.loads(Path(result["evidence"]).read_text())
    assert any("chat.md" in violation for violation in saved["violations"])
    assert not saved["baseline_eligible"]
