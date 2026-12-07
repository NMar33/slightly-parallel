"""Daily developer measurement. Enter via the hub and checkctl run daily."""
import asyncio
import hashlib
import importlib.metadata
import json
import math
import os
import platform
import statistics
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from xml.etree import ElementTree

import daily_fixture
import daily_workload
from compare import AGENT_COUNT, LIMIT, TASK_COUNT, TURNS
from daily_samples import POLL_ROUTES, ResourceSampler, summarize_ultra
from measurement_paths import revision, state_directory

ROOT = Path(__file__).resolve().parents[2]
BASELINE_DAYS = 3
GUARD_TIMEOUT_S = 180
STARTUP_FIELDS = ("cold_health_ms", "cold_tabs_ms", "cold_git_ready_ms", "cold_analytics_ready_ms")
GUARDS = ("tests/test_startup_work.py::test_startup_work_stays_bounded",
          "tests/test_idle_rebuild.py::test_idle_watcher_event_does_no_rebuild",
          "tests/test_resource_budgets.py::test_warmed_dashboard_request_counts")


def write_json(path, data):
    pending = path.with_suffix(".pending")
    with pending.open("w", encoding="utf-8") as stream:
        json.dump(data, stream, allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())
    pending.replace(path)


def run_results(root, kind):
    """Yield each period alongside its saved attempt, including legacy attempt names."""
    for period in (root / "runs").glob("*"):
        for result in (period / kind).glob("*/result.json"):
            yield period.name, result


def history(root, key, *, before=None):
    # Anchor to the earliest eligible result on each of three distinct dates.
    found = {}
    for period, path in sorted(run_results(root, "daily"), key=lambda entry: (
        entry[0], entry[1].parent.name.isdecimal(), entry[1].parent.name.zfill(20),
    )):
        if period in found or (before is not None and period >= before):
            continue
        try:
            row = json.loads(path.read_text())
            if (row["comparison_key"] == key and row["baseline_eligible"] is True
                    and row["outcome"] in ("green", "not proven")):
                metrics = row["timings_ms"]
                if isinstance(metrics, dict) and metrics and all(
                    isinstance(value, (int, float)) and math.isfinite(value) and value > 0
                    for value in metrics.values()
                ):
                    found[period] = metrics
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if len(found) == BASELINE_DAYS:
            break
    return list(found.values())


def assess(data, prior):
    if data["violations"]:
        return "red", "; ".join(data["violations"][:3])
    if data["missing"]:
        return "incomplete", "; ".join(data["missing"][:3])
    if len(prior) < BASELINE_DAYS:
        return "not proven", f"comparable baseline days: {len(prior)}/{BASELINE_DAYS}"
    for key, value in data["timings_ms"].items():
        values = [row.get(key) for row in prior]
        if not all(isinstance(v, (int, float)) and math.isfinite(v) and v > 0 for v in values):
            return "not proven", f"reference data unavailable for {key}"
        if max(values) / min(values) > LIMIT or value > statistics.median(values) * LIMIT:
            return "not proven", f"{key} exceeds daily noise or timing budget; repeat with a paired A/B workload"
    return "green", "required observations complete and timings within the daily reference range"


def guard_checks(work, output, data):
    xml = output / "guards.xml"
    cmd = [sys.executable, "-m", "pytest", "-o", "addopts=", "-q", "--basetemp", str(work / "pytest"),
           "--junitxml", str(xml), *GUARDS]
    env = dict(daily_fixture.scratch_env(), HOME=str(work), SP_SANDBOX="1", SP_LOG_DIR=str(work / "guard-logs"))
    with (output / "guards.log").open("w") as log:
        result = subprocess.run(cmd, cwd=ROOT / "backend", env=env, stdout=log, stderr=subprocess.STDOUT,
                                timeout=GUARD_TIMEOUT_S, check=False)
    if not xml.exists():
        data["missing"].append("guard test report")
        return
    cases = ElementTree.parse(xml).findall(".//testcase")
    data["guard_cases"] = [case.get("name") for case in cases]
    for case in cases:
        failure = case.find("failure")
        if failure is not None and "assert" in (failure.text or "").lower():
            data["violations"].append(f"guard {case.get('name')}: {failure.get('message')}")
        elif len(case):
            data["missing"].append(f"guard incomplete: {case.get('name')}")
    idle = GUARDS[1].split("::")[-1]
    expected = {GUARDS[0].split("::")[-1], GUARDS[2].split("::")[-1],
                f"{idle}[unrelated]", f"{idle}[already-published]"}
    if set(data["guard_cases"]) != expected or (result.returncode and not data["violations"]):
        data["missing"].append(f"guard suite incomplete (exit {result.returncode})")


def comparison_key(duration, minute, sample):
    group = Path("/sys/fs/cgroup") / Path("/proc/self/cgroup").read_text().split("0::")[-1].strip().lstrip("/")
    limits = {name: (group / name).read_text().strip() for name in ("cpu.max", "memory.max", "pids.max")
              if (group / name).is_file()}
    harness = hashlib.sha256()
    for filename in ("daily_fixture.py", "daily_workload.py", "compare.py", "terminal_poll.py", "profile_support.py"):
        harness.update(Path(__file__).with_name(filename).read_bytes())
    return {
        "schema": 2, "host": platform.node(), "kernel": platform.release(), "arch": platform.machine(),
        "python": platform.python_version(), "cpus": sorted(os.sched_getaffinity(0)),
        "cgroup_limits": limits, "workload_sha256": harness.hexdigest(),
        "packages": {name: importlib.metadata.version(name) for name in ("duckdb", "httpx", "uvicorn", "psutil")},
        "seconds": duration, "minute_seconds": minute, "clients": 12,
        "agents": AGENT_COUNT, "tasks": TASK_COUNT, "basic_turns": TURNS,
        "registered_tabs": len(sample.expected_links), "tmux_panes": sample.tmux_count,
        "plain_ptys": len(sample.plain_ids),
    }


async def mixed(work, output, data, duration, minute):
    async with daily_fixture.fixture(ROOT, work / "dashboard") as sample:
        data["comparison_key"] = comparison_key(duration, minute, sample)
        sampler = ResourceSampler(sample.process.pid, output / "resources.jsonl")
        sampler.sample("before")
        try:
            with sampler:
                load = await daily_workload.measure(sample.api, sample.base, sample.data, sample.plain_ids,
                    expected_links=sample.expected_links, duration=duration, minute=minute)
        finally:
            sampler.sample("after")
            data["resources"] = sampler.summary()
            data["startup"] = sample.collect_startup()
            data["missing"].extend(data["resources"]["missing"])
        write_json(output / "workload.json", load)
        data["operations"] = load["totals"]["completed"]
        data["planned"] = load["totals"]["planned"]
        data["violations"].extend(load["violations"])
        data["missing"].extend(load["missing"])
        for name in ("sessions", "tabs"):
            p95 = load["totals"]["latency_ms"][name]["p95"]
            if p95 is None:
                data["missing"].append(f"{name} p95")
            else:
                data["timings_ms"][name + "_p95"] = p95
    data["ultra"] = summarize_ultra(sample.ultra, output / "requests.jsonl", minutes_path=output / "minutes.jsonl")
    data["missing"].extend(data["ultra"]["missing"])
    for route, name in POLL_ROUTES.items():
        expected = data["operations"][name] + (name == "tabs")  # The fixture's successful cold GET.
        recorded = data["ultra"]["completed_polls"][route]
        if recorded != expected:
            data["missing"].append(f"GET {route}: {recorded} complete server records for {expected} successful client reads")
    for name in STARTUP_FIELDS:
        value = data["startup"].get(name)
        if not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            data["missing"].append(name)
        else:
            data["timings_ms"][name] = value


def metrics_line(data):
    fields = [f"{name}={value:.1f} ms" for name, value in data["timings_ms"].items()]
    if "operations" in data:
        fields.append(f"completed={sum(data['operations'].values())}/{sum(data['planned'].values())}")
    if "resources" in data:
        during = data["resources"]["phases"].get("during", {})
        rss = during.get("rss_bytes", {}).get("max")
        if rss is not None:
            fields.append(f"peak sampled RSS={rss / 2**20:.1f} MiB")
    if "ultra" in data:
        wait = data["ultra"]["request_metrics"]["view_wait_ms"]["max"]
        if wait is not None:
            fields.append(f"max view wait={wait:.1f} ms")
    return ", ".join(fields)


def measure(*, period: str, attempt_id: int,
            duration=daily_workload.MIXED_SECONDS, minute=daily_workload.MINUTE_SECONDS):
    if not os.environ.get("VERIFY_HUB_SLOT"):
        raise ValueError("daily measurements require the local test hub")
    now = datetime.now().astimezone()
    root = state_directory("merkhet-perf")
    output = root / "runs" / period / "daily" / str(attempt_id)
    output.mkdir(mode=0o700, parents=True)
    data = {"revision": revision(ROOT), "started": now.isoformat(), "period": period, "attempt_id": attempt_id,
            "timings_ms": {}, "comparison_key": {}, "violations": [], "missing": []}
    write_json(output / "manifest.json", {"revision": data["revision"], "started": data["started"], "period": period,
                                         "attempt_id": attempt_id, "scenario": "daily",
                                         "duration_seconds": duration, "minute_seconds": minute})
    with tempfile.TemporaryDirectory(prefix="merkhet-daily-") as directory:
        try:
            work = Path(directory)
            guard_checks(work, output, data)
            asyncio.run(mixed(work, output, data, duration, minute))
        except daily_fixture.WrongColdTabs as exc:
            data["violations"].append(str(exc))
        except Exception as exc:  # noqa: BLE001 - preserve partial evidence for an incomplete attempt
            data["missing"].append(f"{type(exc).__name__}: {exc}")
    prior = history(root, data["comparison_key"], before=period)
    outcome, reason = assess(data, prior)
    data.update(outcome=outcome, reason=reason, baseline_days=len(prior),
                baseline_eligible=not data["violations"] and not data["missing"], finished=datetime.now().astimezone().isoformat())
    write_json(output / "result.json", data)
    return {"outcome": outcome, "metrics": metrics_line(data), "evidence": str(output / "result.json"), "reason": reason}
