"""Weekly one-process soak. The operator chooses when to run it via checkctl."""
import asyncio
import hashlib
import importlib.metadata
import json
import os
import platform
import socket
import tempfile
from datetime import datetime
from pathlib import Path

import weekly_cycles
import weekly_fixture
from daily import ROOT, run_results, write_json
from measurement_paths import revision, state_directory
from weekly_evidence import SAMPLE_INTERVAL_S, WeeklyEvidence, assess_windows

WARMUP_S, WORK_S, REST_S, CYCLES = 900, 1200, 600, 6


def history(root, key, sha, attempt_id):
    healthy, repeat = [], None
    claims = sorted((int(path.parent.name), period, path) for period, path in run_results(root, "weekly")
                    if path.parent.name.isdecimal())
    seen = set()
    for claim, period, path in claims:
        if claim in seen or claim >= attempt_id:
            continue
        try:
            row = json.loads(path.read_text())
            if (row["attempt_id"] != claim or row["period"] != period or row["comparison_key"] != key
                    or row["outcome"] not in ("green", "not proven") or not isinstance(row["windows"], list)):
                continue
            seen.add(claim)
            if row["baseline_eligible"] is True and row["suspected"] is False and len(healthy) < 3:
                healthy.append(row["windows"])
            elif row["suspected"] is True and row["revision"] == sha:
                repeat = row["windows"]
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return healthy, repeat


def comparison_key(schedule):
    harness = hashlib.sha256()
    for name in ("weekly", "weekly_fixture", "weekly_cycles", "weekly_probe", "weekly_evidence", "terminal_poll", "profile_support"):
        harness.update(Path(__file__).with_name(name + ".py").read_bytes())
    group = Path("/sys/fs/cgroup") / Path("/proc/self/cgroup").read_text().split("0::")[-1].strip().lstrip("/")
    limits = {n: (group / n).read_text().strip() for n in ("cpu.max", "memory.max", "pids.max") if (group / n).is_file()}
    return {"host": platform.node(), "arch": platform.machine(), "kernel": platform.release(),
            "python": platform.python_version(), "cpus": sorted(os.sched_getaffinity(0)), "cgroup_limits": limits,
            "packages": {n: importlib.metadata.version(n) for n in ("httpx", "uvicorn", "duckdb", "psutil", "websockets")},
            "harness_sha256": harness.hexdigest(), "schedule": schedule}


def verdict(resource, missing, violations):
    if missing or resource["outcome"] == "incomplete":
        return "incomplete", "; ".join((missing + resource.get("missing", []))[:3])
    if violations:
        return "red", "; ".join(violations[:3])
    return resource["outcome"], resource["reason"]


def readers(sample):
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(2)
        conn.connect(str(sample.reader_socket))
        with conn.makefile("rb") as stream:
            pid, count = map(int, stream.readline(64).split())
        if pid != sample.process.pid or count < 0:
            raise ValueError("invalid scratch reader identity")
        return count


async def exercise(work, output, data, schedule):
    warm, load, rest, interval, cycles = (schedule[k] for k in ("warmup_s", "work_s", "rest_s", "interval_s", "cycles"))
    async with weekly_fixture.fixture(ROOT, work) as sample:
        fixed = await sample.verify()
        data["fixed_data"] = fixed
        data["pid"] = sample.process.pid
        sampler = WeeklyEvidence(sample.process.pid, output / "resources.jsonl",
                                 interval_s=interval, reader_count=lambda: readers(sample))
        loop = asyncio.get_running_loop()
        try:
            with sampler.window("warmup", warm):
                end = loop.time() + warm
                # Warm the same caches, worker pools and PTY paths measured by later cycles.
                warm_work = warm - rest
                if warm_work <= 0:
                    raise ValueError("warmup needs an active phase followed by a rest")
                warmed = await weekly_cycles.run_cycle(sample, cycles + 1, load_seconds=warm_work,
                                                       poll_bursts=max(1, round(warm_work / 10)))
                data["warmup"] = warmed
                data["missing"].extend(warmed["missing"])
                data["violations"].extend(warmed["violations"])
                await asyncio.sleep(max(0, end - loop.time()))
            for n in range(1, cycles + 1):
                with sampler.window(f"work-{n}", load):
                    result, current = await asyncio.gather(
                        weekly_cycles.run_cycle(sample, n, load_seconds=load, poll_bursts=max(1, round(load / 10))),
                        sample.verify(after_baseline=True), return_exceptions=True,
                    )
                    if isinstance(current, BaseException):
                        raise current
                    if isinstance(result, BaseException):
                        raise result
                    if current != fixed:
                        data["missing"].append(f"cycle {n}: fixed dataset changed")
                    data["cycles"].append(result)
                    data["missing"].extend(result["missing"])
                    data["violations"].extend(result["violations"])
                with sampler.window(f"rest-{n}", rest):
                    await asyncio.sleep(rest)
            if await sample.verify(after_baseline=True) != fixed:
                data["missing"].append("final fixed dataset changed")
        finally:
            sampled = sampler.finish()
            data["windows"] = sampled["windows"]
            data["missing"].extend(sampled["missing"])


def metrics_line(data):
    metrics = data.get("assessment", {}).get("metrics", {})
    fields = [f"cycles={len(data['cycles'])}/{data['schedule']['cycles']}"]
    if metrics:
        rss = metrics["rss_bytes"]["rest_medians"]
        fields.extend((f"rest RSS={rss[-1] / 2**20:.1f} MiB",
                       f"RSS change={(rss[-1] - rss[0]) / (len(rss)-1) / 2**20:.2f} MiB/cycle"))
        for key in ("readers", "threads", "fds_or_handles", "children"):
            fields.append(f"{key}={metrics[key]['rest_medians'][-1]:g}")
    return ", ".join(fields)


def measure(*, period: str, attempt_id: int, warmup_s: float = WARMUP_S, work_s: float = WORK_S, rest_s: float = REST_S,
            interval_s: float = SAMPLE_INTERVAL_S, cycles=CYCLES):
    if not os.environ.get("VERIFY_HUB_SLOT"):
        raise ValueError("weekly measurements require the local test hub")
    root = state_directory("merkhet-perf")
    output = root / "runs" / period / "weekly" / str(attempt_id)
    output.mkdir(mode=0o700, parents=True)
    schedule = dict(warmup_s=warmup_s, work_s=work_s, rest_s=rest_s, interval_s=interval_s, cycles=cycles)
    sha = revision(ROOT)
    data: dict = dict(period=period, attempt_id=attempt_id, revision=sha, started=datetime.now().astimezone().isoformat(),
                schedule=schedule, comparison_key=comparison_key(schedule), cycles=[], missing=[], violations=[], windows=[])
    write_json(output / "manifest.json", data)
    verified_loss = None
    try:
        with tempfile.TemporaryDirectory(prefix="merkhet-weekly-") as directory:
            asyncio.run(exercise(Path(directory), output, data, schedule))
    except weekly_fixture.VerifiedWeeklyDataLoss as error:
        verified_loss = str(error)
        data["violations"].append(verified_loss)
    except Exception as error:  # noqa: BLE001 - retain partial evidence and leave appointment retryable
        data["missing"].append(f"{type(error).__name__}: {error}")
    prior, repeat = history(root, data["comparison_key"], sha, attempt_id)
    assessed = assess_windows(data["windows"], interval_s=interval_s, rest_s=rest_s, work_s=work_s,
                              expected_cycles=cycles, healthy_histories=prior, repeat=repeat)
    # Stopping on confirmed data loss can itself leave later sample windows absent.
    outcome, reason = ("red", verified_loss) if verified_loss is not None else verdict(
        assessed, data["missing"], data["violations"])
    complete = outcome in ("green", "not proven")
    data.update(outcome=outcome, reason=reason, assessment=assessed, finished=datetime.now().astimezone().isoformat(),
                baseline_eligible=complete and assessed["baseline_eligible"], suspected=complete and assessed["suspected"])
    write_json(output / "result.json", data)
    return {"outcome": outcome, "reason": reason, "metrics": metrics_line(data), "evidence": str(output / "result.json")}
