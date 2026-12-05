"""Read GitHub run metadata and Windows Get-Content trial evidence."""

from __future__ import annotations

import json
import os
import sys
from collections import Counter
from math import inf
from pathlib import Path

REQUIRED_PATHS = frozenset({"pty_powershell", "ws_powershell", "window_powershell"})
NATIVE_COMPARISONS = frozenset({"conhost", "windows_terminal"})
RECORDS = 238_304
LADDER_CONFIG = Path(__file__).resolve().parents[2] / "desktop/e2e/bench/output-ladder-config.json"


def selected_run(runs: list[dict], sha: str, requested_id: str = "") -> int:
    dispatches = [
        run for run in runs
        if run["event"] == "workflow_dispatch" and run["displayTitle"] == "Terminal bench"
    ]
    if requested_id:
        run = next((row for row in dispatches if str(row["databaseId"]) == requested_id), None)
        if run is None:
            raise ValueError(f"run {requested_id} is not a Terminal bench dispatch in the recent branch runs")
    else:
        run = next((row for row in dispatches if row["headSha"] == sha), None)
    if run is None:
        if dispatches:
            run = dispatches[0]
        else:
            raise ValueError("no run")
    run_id = run["databaseId"]
    if run["headSha"] != sha:
        raise ValueError(f"run {run_id} is for {run['headSha'][:7]}")
    if run["status"] != "completed":
        raise ValueError(f"run {run_id} is still {run['status']}")
    if run["conclusion"] != "success":
        raise ValueError(f"run {run_id} ended: {run['conclusion']}")
    return run_id


def check_trials(trials: list[dict]) -> None:
    cases = REQUIRED_PATHS | NATIVE_COMPARISONS
    measured_rounds = json.loads(LADDER_CONFIG.read_text(encoding="utf-8"))["profileMeasuredRounds"]
    # The focused content profile is the only ladder that runs these five
    # cases on Windows. Round zero is the warmup.
    expected = Counter((case, round_) for case in cases for round_ in range(1 + measured_rounds))
    if Counter((row["case"], row["round"]) for row in trials) != expected:
        raise ValueError(f"expected all Windows Get-Content paths in rounds 0 through {measured_rounds}")
    for row in trials:
        case = row["case"]
        label = f"{case} round {row['round']}"
        if row["os"] != "win32" or row["warmup"] is not (row["round"] == 0):
            raise ValueError(f"unexpected platform or warmup for {label}")
        status = row["status"]
        if case in NATIVE_COMPARISONS and status == "unavailable":
            continue
        if status != "ok":
            raise ValueError(f"{label} is {status}")
        if case in REQUIRED_PATHS and (
            row.get("record_count") != RECORDS or row.get("records_in_order") is not True
        ):
            raise ValueError(f"{label} did not deliver all {RECORDS} records in order")
        if not row["warmup"] and case in REQUIRED_PATHS:
            fields = ("reader_ms", "visible_ms") if case == "window_powershell" else ("reader_ms",)
            for name in fields:
                timing = row.get(name)
                if not isinstance(timing, (int, float)) or isinstance(timing, bool) or not 0 < timing < inf:
                    raise ValueError(f"{label} is missing a positive {name}")


if __name__ == "__main__":
    action, value = sys.argv[1:]
    try:
        if action == "select":
            print(selected_run(json.load(sys.stdin), value, os.environ.get("SP_TERMINAL_BENCH_RUN", "")))
        else:
            check_trials(json.loads(Path(value).read_text(encoding="utf-8")))
    except (OSError, KeyError, TypeError, ValueError) as exc:
        sys.exit(str(exc))
