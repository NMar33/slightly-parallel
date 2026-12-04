import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/perf"))
import compare


@pytest.mark.parametrize(("status", "flag", "expected"), [
    (1, [], 1), (1, ["--report-only"], 0), (0, ["--report-only"], 0), (2, ["--report-only"], 2),
])
def test_report_only_accepts_measured_regression_and_preserves_errors(monkeypatch, status, flag, expected):
    async def measured(_base, _candidate):
        return status

    monkeypatch.setattr(compare, "run", measured)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(sys, "argv", ["compare.py", str(ROOT), str(ROOT), *flag])
    assert compare.main() == expected
