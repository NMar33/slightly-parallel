"""Compare the short synthetic profile on one Linux host, in four alternating pairs."""
import argparse
import hashlib
import importlib.metadata
import json
import math
import os
import platform
import re
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

from compare import PAIR_COUNT, compare
from profile_guard import run_sample
from profile_replay import MIX, NON_HTTP, WINDOWS, plan

WORKER = Path(__file__).with_name("profile_worker.py")
FULL_TIMEOUT_S = 150 * 60
SAMPLE_TIMEOUT_S = 15 * 60
SMALL_TIMEOUT_S = 90
GIT_CHECK_TIMEOUT_S = 10
QUIET_SPREAD = 1.10
# p95 of completed live HTTP requests, ms, in the published three windows.
LIVE = {
    "ordinary": (2163.39, 382.47, 5248.93, 1091.05, 461.45, 490.73, 3653.72, 10805.32),
    "peak": (1540.06, 300.22, 7072.12, 1221.08, 627.90, 539.89, 4557.93, 16034.69),
    "cold": (10701.34, 559.48, 26196.16, 2232.34, 1052.45, 576.62, 15237.47, 14054.85),
}
LIVE_METRICS = ("http", "pane_pos", "terminal_sessions", "sessions", "monitor", "messages_waiting", "tabs", "turns")
LIVE_STARTUP = {"git_ready_ms": 35024, "analytics_ready_ms": 216061}
LIVE_P50 = {"ordinary": 132.745, "peak": 97.125, "cold": 368.245}
LIVE_FIRST = {"health": (2892, 303.90), "tabs": (19837, 15297.86), "terminal_sessions": (46225, 45928.03)}
LIVE_HTTP_STATUS = {"ordinary": (6062, 617, 7, 0), "peak": (9737, 575, 0, 0), "cold": (471, 30, 1, 0)}
LIVE_TABLES = {"ordinary": 1146 * 90 / 3600, "peak": 1296 * 90 / 3600, "cold": 107}
COUNT_TOLERANCE = 5
LATENCY_TOLERANCE = 20


def judge(ratios):
    if len(ratios) != PAIR_COUNT or not all(_number(r) and r > 0 for r in ratios):
        return {"verdict": "not proven", "ratios": ratios}
    change, verdict = compare(ratios)
    return {"verdict": verdict, "change_pct": change, "ratios": ratios,
            "max_min_ratio": max(ratios) / min(ratios)}


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def metrics(sample):
    if "control_ms" in sample:
        return {"control.p95_ms": sample["control_ms"]}
    values = {"server.peak_rss_mib": sample.get("server_peak_rss_mib"),
              "tree.peak_rss_mib": _mib(sample.get("resources", {}).get("tree_rss_peak_bytes")),
              "cold.app_ready_from_launch_ms": sample.get("startup", {}).get("app_ready_from_launch_ms")}
    for name, window in sample.get("windows", {}).items():
        for route, times in {**window["latency_ms"], "http": window.get("http_latency_ms", {}),
                             "publication": _publication_times(sample, name)}.items():
            for percentile in ("p50", "p95"):
                values[f"{name}.{route}.{percentile}_ms"] = times.get(percentile)
        if name == "cold":
            for route in LIVE_FIRST:
                for key in ("latency_ms", "since_ready_ms"):
                    values[f"cold.first.{route}.{key}"] = window.get("first", {}).get(route, {}).get(key)
    for name in LIVE_STARTUP:
        values["cold." + name] = sample.get("telemetry", {}).get("readiness", {}).get(name)
    return values


def _mib(value):
    return value / 2**20 if _number(value) else None


def _gap(runs, read, target=None, tolerance=None) -> dict[str, Any]:
    entry: dict[str, Any] = {"target": target, "tolerance_pct": tolerance}
    for side in ("base", "candidate"):
        observations = [read(row["sample"]) for row in runs if row["side"] == side]
        valid = [value for value in observations if _number(value)]
        center = statistics.median(valid) if valid else None
        delta = center - target if center is not None and target is not None else None
        percent = delta * 100 / target if delta is not None and target else None
        entry[side] = {"samples": len(valid), "expected_samples": PAIR_COUNT, "median": center,
                       "gap": delta, "gap_pct": percent,
                       "within_tolerance": abs(percent) <= tolerance if percent is not None and tolerance is not None else None}
    return entry


def _window(sample, name):
    return sample.get("windows", {}).get(name, {})


def _event_count(sample, name, operation, key):
    window = _window(sample, name)
    if not window:
        return None
    return window.get("counts", {}).get(operation, {}).get(key, 0)


def _http_count(sample, name, key):
    counts = _window(sample, name).get("counts")
    if counts is None:
        return None
    return sum(row.get(key, 0) for operation, row in counts.items() if operation not in NON_HTTP)


def _latency(sample, name, route, percentile):
    window = _window(sample, name)
    if route == "http":
        return window.get("http_latency_ms", {}).get(percentile)
    return window.get("latency_ms", {}).get(route, {}).get(percentile)


def _scored(sample, name, route):
    if route == "http":
        return _window(sample, name).get("http_latency_ms", {}).get("n")
    window = _window(sample, name)
    if not window:
        return None
    counts = window.get("counts", {}).get(route, {})
    return counts.get("completed", 0) - counts.get("proxy", 0)


def _status_count(sample, name, status_class):
    window = _window(sample, name)
    if not window:
        return None
    return sum(count for rows in window.get("status", {}).values() for code, count in rows.items()
               if str(code).startswith(str(status_class)))


def _telemetry(sample, name, field):
    return sample.get("telemetry", {}).get("windows", {}).get(name, {}).get(field)


def _publication_times(sample, name):
    observed = _telemetry(sample, name, "publication_latency_ms")
    return observed if observed and observed.get("complete") is True else {}


def _miniature_window(runs, name):
    available = {}
    for route, target in zip(LIVE_METRICS, LIVE[name], strict=True):
        observed = _gap(runs, lambda sample, route=route: _latency(sample, name, route, "p95"), target)
        if any(observed[side]["samples"] for side in ("base", "candidate")):
            available[route] = {"p95_ms": observed,
                                "valid_responses": _gap(runs, lambda sample, route=route: _scored(sample, name, route))}
    result = {"latency": available}
    if name == "cold":
        result["first"] = _first_cold(runs, tolerance=None)
    return result


def _first_cold(runs, *, tolerance):
    return {
        route: {key: _gap(runs, lambda sample, route=route, key=key:
                         _window(sample, "cold").get("first_valid_completion", {}).get(route, {}).get(key), target, tolerance)
                for key, target in zip(("since_ready_ms", "latency_ms"), targets, strict=True)}
        for route, targets in LIVE_FIRST.items()
    }


def _fidelity_window(runs, name):
    window = WINDOWS[name]
    minutes = window.duration / 60
    target_requests = sum(window.bucket_counts)
    planned = Counter(event.operation for event in plan(name) if event.operation not in NON_HTTP)
    routes = {
        route: {
            "live_source_requests": row[window.column],
            "live_share_pct": 100 * int(row[window.column]) / sum(int(item[window.column]) for item in MIX),
            "planned_requests": planned[route],
            "completed": _gap(runs, lambda sample, route=route: _event_count(sample, name, route, "completed"), planned[route], COUNT_TOLERANCE),
            "proxy_completed": _gap(runs, lambda sample, route=route: _event_count(sample, name, route, "proxy")),
        }
        for row in MIX if row[window.column] for route in (row[0],)
    }
    latencies = {
        route: {"p95_ms": _gap(runs, lambda sample, route=route: _latency(sample, name, route, "p95"), target, LATENCY_TOLERANCE),
                "valid_responses": _gap(runs, lambda sample, route=route: _scored(sample, name, route))}
        for route, target in zip(LIVE_METRICS, LIVE[name], strict=True)
    }
    for route in LIVE_METRICS:
        latencies[route]["p50_ms"] = _gap(
            runs, lambda sample, route=route: _latency(sample, name, route, "p50"),
            LIVE_P50[name] if route == "http" else None, LATENCY_TOLERANCE if route == "http" else None,
        )
    completed_rate = _gap(runs, lambda sample: value / minutes
                          if (value := _http_count(sample, name, "completed")) is not None else None,
                          target_requests / minutes, COUNT_TOLERANCE)
    result = {
        "source": window.origin, "offered_seconds": window.duration, "target_bucket_requests": window.bucket_counts,
        "actual_duration_s": _gap(runs, lambda sample: _window(sample, name).get("actual_s")),
        "http": {**{key: _gap(runs, lambda sample, key=key: _http_count(sample, name, key),
                               target_requests if key == "completed" else None,
                               COUNT_TOLERANCE if key == "completed" else None)
                    for key in ("planned", "started", "completed", "proxy", "arrived_late", "missed", "errors")},
                 "completed_per_minute": completed_rate,
                 "omitted_source_pct": _gap(runs, lambda sample: _window(sample, name).get("omitted_source_pct")),
                 "status": {
                     f"{code}xx": _gap(runs, lambda sample, code=code: _status_count(sample, name, code),
                                       target * target_requests / sum(LIVE_HTTP_STATUS[name]))
                     for code, target in enumerate(LIVE_HTTP_STATUS[name], 2)
                 },
                 "server_completed": _gap(runs, lambda sample: _telemetry(sample, name, "http_completed"))},
        "operations": routes, "latency": latencies,
        "capture_completed": _gap(runs, lambda sample: _event_count(sample, name, "capture", "completed"),
                                  window.captures, COUNT_TOLERANCE),
        "message_acknowledgements": _gap(runs, lambda sample: _window(sample, name).get("message_acknowledgements"),
                                         planned["message_send"], COUNT_TOLERANCE),
        "rebuilds": {
            "full_publications": _gap(runs, lambda sample: _telemetry(sample, name, "publications"),
                                      window.full_publications, COUNT_TOLERANCE),
            "tables_replaced": _gap(runs, lambda sample: _telemetry(sample, name, "tables"), LIVE_TABLES[name]),
            "duration_ms": {field: _gap(runs, lambda sample, field=field:
                                         (_telemetry(sample, name, "publication_latency_ms") or {}).get(field))
                            for field in ("n", "p50", "p95")},
            "rebuild_proxy_completed": _gap(runs, lambda sample: _event_count(sample, name, "rebuild_proxy", "completed")),
        },
        "terminal": {
            "live_target_attempts": window.output_attempts, "live_target_attempt_bytes": window.output_bytes,
            "exact_gap_available": False,
            "boundary": "The live accumulator includes failed timed send attempts and excludes replay on reconnect. Synthetic PTY input and subscriber receipts have different boundaries.",
            "synthetic_planned_marker_bytes": sum(event.amount for event in plan(name) if event.operation == "terminal_output"),
            "emitted_marker_bytes": _gap(runs, lambda sample: _window(sample, name).get("terminal_transport", {}).get("emitted_marker_bytes")),
            "emitted_sequences": _gap(runs, lambda sample: _window(sample, name).get("terminal_transport", {}).get("emitted_sequences")),
            "subscriber_receipts": _gap(runs, lambda sample: _terminal_receipts(sample, name)),
        },
    }
    if name == "cold":
        result["first"] = _first_cold(runs, tolerance=LATENCY_TOLERANCE)
    return result


def _terminal_receipts(sample, name):
    counts = _window(sample, name).get("terminal_transport", {}).get("observed_sequences")
    return sum(counts) if counts is not None else None


def fidelity(runs):
    if any(row["sample"].get("miniature") for row in runs):
        miniature = [row for row in runs if row["sample"].get("miniature")]
        present = {name for row in miniature for name in row["sample"].get("windows", {})}
        return {"status": "not proven", "reason": "miniature timings only illustrate scale; workload sizes differ",
                "windows": {name: _miniature_window(miniature, name) for name in WINDOWS if name in present}}
    return {
        "status": "not proven",
        "reason": "Client response and terminal proxy boundaries cannot establish full historical equivalence.",
        "latency_boundary": "Live server wall vs synthetic client wall. Ordinary/peak latency targets describe whole hours.",
        "windows": {name: _fidelity_window(runs, name) for name in WINDOWS},
        "startup": {
            **{key: _gap(runs, lambda sample, key=key: sample.get("telemetry", {}).get("readiness", {}).get(key),
                         target, LATENCY_TOLERANCE) for key, target in LIVE_STARTUP.items()},
            "app_ready_from_launch_ms": _gap(runs, lambda sample: sample.get("startup", {}).get("app_ready_from_launch_ms")),
        },
        "resources": {
            "live_server_rss_mib": 1718.8, "live_server_lifetime_peak_mib": 1856.1,
            "exact_gap_available": False,
            "boundary": "No live per-window server or tree peak RSS was available. The observed live point and lifetime peak are context.",
            "server_peak_rss_mib": _gap(runs, lambda sample: sample.get("server_peak_rss_mib")),
            "tree_sampled_peak_rss_mib": _gap(runs, lambda sample: _mib(sample.get("resources", {}).get("tree_rss_peak_bytes"))),
        },
    }


def _required_metrics():
    return {"server.peak_rss_mib", "tree.peak_rss_mib", "cold.app_ready_from_launch_ms",
            *(f"{name}.{route}.{p}_ms" for name in WINDOWS for route in (*LIVE_METRICS, "publication")
              for p in ("p50", "p95")),
            *("cold." + name for name in LIVE_STARTUP),
            *(f"cold.first.{route}.{key}" for route in LIVE_FIRST for key in ("latency_ms", "since_ready_ms"))}


def _missed_fractions(runs):
    pairs = {}
    for row in runs:
        pairs.setdefault(row["pair"], {})[row["side"]] = row["sample"]
    result = {}
    for name in WINDOWS:
        rates = []
        for number, pair in sorted(pairs.items()):
            if set(pair) != {"base", "candidate"}:
                continue
            observations = {}
            for side, sample in pair.items():
                planned = _http_count(sample, name, "planned")
                missed = _http_count(sample, name, "missed")
                if planned and missed is not None:
                    observations[side] = {"planned": planned, "missed": missed, "fraction": missed / planned}
            if set(observations) == {"base", "candidate"}:
                change = 100 * (observations["candidate"]["fraction"] - observations["base"]["fraction"])
                rates.append({"pair": number, **observations, "difference_pp": change})
        if rates:
            result[name] = {"pairs": rates, "median_difference_pp": statistics.median(r["difference_pp"] for r in rates)}
    return result


def assess(runs):
    result: dict[str, Any] = _assess(runs)
    if coverage := _missed_fractions(runs):
        result["missed_http"] = coverage
    return result


def _assess(runs):
    pairs = {}
    reference = None
    for row in runs:
        data = row["sample"]
        windows = data["windows"]
        if not windows or any(w["missing"] or w["violations"] for w in windows.values()):
            return {"verdict": "not proven", "reason": "incomplete replay or incorrect data"}
        control = "control_ms" in data
        if not control and not data["miniature"] and (
            windows.keys() != WINDOWS.keys() or not data.get("readback")
            or data.get("telemetry", {}).get("invalid_records") != 0
            or not data.get("telemetry", {}).get("segments")
        ):
            return {"verdict": "not proven", "reason": "published readback or telemetry was incomplete"}
        if data.get("seed", {}).get("differences"):
            return {"verdict": "not proven", "reason": "the seed differs from its planned aggregate profile"}
        for window in windows.values():
            if any(counts.get("completed") != counts.get("planned") for counts in window["counts"].values()):
                return {"verdict": "not proven", "reason": "offered operations did not all complete"}
        signature = (control, data["seed"], data["git"], data["terminals"], data["miniature"],
                     {name: (w.get("duration_s"), {op: counts["planned"] for op, counts in w["counts"].items()})
                      for name, w in windows.items()})
        if reference is not None and signature != reference:
            return {"verdict": "not proven", "reason": "synthetic datasets or planned operations differ"}
        reference = signature
        if row["side"] in pairs.setdefault(row["pair"], {}):
            return {"verdict": "not proven", "reason": "duplicate sample"}
        pairs[row["pair"]][row["side"]] = metrics(data)
    if reference is None or sorted(pairs) != list(range(1, PAIR_COUNT + 1)) or any(set(p) != {"base", "candidate"} for p in pairs.values()):
        return {"verdict": "not proven", "reason": "four independent pairs are required"}
    control, _, _, _, miniature, _ = reference
    keys = set(pairs[1]["base"])
    required = {"control.p95_ms"} if control else _required_metrics() if not miniature else set()
    if not keys or not required <= keys or any(keys != set(values) for p in pairs.values() for values in p.values()):
        return {"verdict": "not proven", "reason": "metric coverage differs"}
    results = {}
    for key in sorted(keys):
        ratios = [p["candidate"][key] / p["base"][key] for p in pairs.values()
                  if _number(p["base"][key]) and p["base"][key] > 0
                  and _number(p["candidate"][key]) and p["candidate"][key] > 0]
        results[key] = judge(ratios)
    outcomes = {r["verdict"] for r in results.values()}
    if miniature and not control:
        return {"verdict": "not proven", "reason": "miniature replay checks execution only", "metrics": results}
    if any(len(results[key]["ratios"]) != PAIR_COUNT for key in required):
        return {"verdict": "not proven", "reason": "required paired evidence was unavailable", "metrics": results}
    verdict = "regression" if "regression" in outcomes else "not proven" if "not proven" in outcomes else "within limit"
    return {"verdict": verdict, "metrics": results, "scope": "control" if control else "synthetic replay"}


def control_assessment(experiments):
    def measurement(mode):
        return experiments.get(mode, {}).get("metrics", {}).get("control.p95_ms", {})

    def quiet(mode):
        value = measurement(mode)
        return value.get("max_min_ratio", math.inf) <= QUIET_SPREAD and abs(value.get("change_pct", math.inf)) <= 10

    first, final = quiet("aa"), quiet("aa_after")
    detected = measurement("injected").get("verdict") == "regression"
    return {"verdict": "control passed" if first and detected and final else "not proven",
            "aa_quiet": first, "aa_after_quiet": final, "injected_detected": detected}


def save(path, report):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete=False) as stream:
        pending = Path(stream.name)
        try:
            json.dump(report, stream, allow_nan=False, indent=1)
            stream.flush()
            os.fsync(stream.fileno())
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)


def _checkout_git(tree: Path, *args: str) -> bytes:
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    try:
        return subprocess.run(["git", "--no-optional-locks", "-C", str(tree), *args], env=env,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=GIT_CHECK_TIMEOUT_S, check=True).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("could not verify the measured Git checkout") from exc


def checkout_revision(tree: Path) -> str:
    root = Path(os.fsdecode(_checkout_git(tree, "rev-parse", "--show-toplevel").rstrip(b"\n")))
    if root.resolve() != tree:
        raise RuntimeError("the measured path is not the root of its Git checkout")
    sha = _checkout_git(tree, "rev-parse", "--verify", "HEAD^{commit}").strip().decode("ascii")
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", sha):
        raise RuntimeError("could not verify the full measured commit SHA")
    return sha


def require_checkout(tree: Path, sha: str, side: str) -> None:
    if checkout_revision(tree) != sha:
        raise RuntimeError(f"{side} checkout revision changed during comparison")
    if _checkout_git(tree, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignore-submodules=none"):
        raise RuntimeError(f"{side} checkout is dirty; tracked changes and non-ignored untracked files invalidate the measurement")


def collect(base, candidate, *, expected_shas, mode, at, deadline, checkpoint):
    runs = []
    for pair in range(1, PAIR_COUNT + 1):
        sides = ("base", "candidate") if pair % 2 else ("candidate", "base")
        for side in sides:
            tree = base if side == "base" else candidate
            timeout = SAMPLE_TIMEOUT_S if mode == "full" else SMALL_TIMEOUT_S
            remaining = min(timeout, deadline - time.monotonic())
            if remaining <= 0:
                raise TimeoutError("comparison exceeded its time budget")
            args = ["--tree", str(tree), "--at", at, "--mode", mode, "--side", side]
            require_checkout(tree, expected_shas[side], side)
            try:
                result = run_sample(WORKER, args, timeout_s=remaining)
            finally:
                require_checkout(tree, expected_shas[side], side)
            runs.append({"pair": pair, "side": side, "sample": result})
            checkpoint(runs)
            for window in result["windows"].values():
                if window["missing"] or window["violations"]:
                    return runs
    return runs


def interrupted(_signal, _frame):
    raise KeyboardInterrupt


def measurement_environment(*, include_control=False):
    directory = WORKER.parent
    harness = hashlib.sha256()
    dependencies = (
        "compare", "terminal_poll", "profile_compare", "profile_data", "profile_fixture_runtime",
        "profile_guard", "profile_ready", "profile_replay", "profile_sample", "profile_support", "profile_worker",
    )
    if include_control:
        dependencies += ("daily_fixture", "profile_control")
    for name in sorted(dependencies):
        path = directory / (name + ".py")
        harness.update(path.name.encode("ascii"))
        harness.update(path.read_bytes())
    group = Path("/sys/fs/cgroup") / Path("/proc/self/cgroup").read_text().split("0::")[-1].strip().lstrip("/")
    return {"runner": "GitHub Actions" if os.getenv("GITHUB_ACTIONS") == "true" else "local",
            "arch": platform.machine(), "kernel": platform.release(), "python": platform.python_version(),
            "cpus": sorted(os.sched_getaffinity(0)), "scratch_free_bytes": shutil.disk_usage("/tmp").free,
            "limits": {name: (group / name).read_text().strip() for name in ("cpu.max", "memory.max", "pids.max")
                       if (group / name).is_file()},
            "packages": {name: importlib.metadata.version(name) for name in ("httpx", "uvicorn", "duckdb", "psutil", "websockets")},
            "harness_sha256": harness.hexdigest()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("candidate", type=Path)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--miniature", action="store_true")
    modes.add_argument("--full", action="store_true", help="480 seconds of offered load per sample")
    parser.set_defaults(prove=False)
    if WORKER.with_name("profile_control.py").is_file():
        modes.add_argument("--prove", action="store_true", help="A/A and an injected 40 percent slowdown on one checkout")
    parser.add_argument("--output", type=Path, required=True, help="new JSON report; checkpointed after each sample")
    args = parser.parse_args()
    if sys.platform != "linux" or sys.version_info < (3, 11):
        parser.error("requires Linux and Python 3.11+ with the backend development dependencies")
    trees = tuple(tree.resolve() for tree in (args.base, args.candidate))
    if not all((tree / "backend/backend/server.py").is_file() for tree in trees):
        parser.error("base and candidate must be dashboard checkouts")
    if args.prove and trees[0] != trees[1]:
        parser.error("--prove requires the same checkout for both variants")
    at = datetime.now().replace(microsecond=0).isoformat()
    report = {"at": at, "mode": "proof" if args.prove else "full" if args.full else "miniature",
              "verdict": "not proven", "experiments": {}}
    try:
        with args.output.open("x", encoding="utf-8") as stream:
            json.dump(report, stream)
    except FileExistsError:
        parser.error("report already exists; select a new output file")
    signal.signal(signal.SIGTERM, interrupted)
    deadline = time.monotonic() + FULL_TIMEOUT_S
    try:
        checkouts = dict(zip(("base", "candidate"), trees, strict=True))
        expected_shas = {side: checkout_revision(tree) for side, tree in checkouts.items()}
        report.update({f"{side}_sha": sha for side, sha in expected_shas.items()})
        for side, tree in checkouts.items():
            require_checkout(tree, expected_shas[side], side)
        report["environment"] = measurement_environment(include_control=args.prove)
        save(args.output, report)
        for mode in (("aa", "injected", "aa_after") if args.prove else (report["mode"],)):
            experiment: dict = {"runs": []}
            report["experiments"][mode] = experiment

            def checkpoint(runs, experiment=experiment, mode=mode):
                experiment["runs"] = runs
                save(args.output, report)
                print(f"{mode}: saved {len(runs)}/{PAIR_COUNT * 2} samples", flush=True)

            runs = collect(*trees, expected_shas=expected_shas, mode="aa" if mode == "aa_after" else mode,
                           at=at, deadline=deadline, checkpoint=checkpoint)
            experiment.update(assess(runs))
            if not args.prove:
                experiment["live_comparison"] = fidelity(runs)
                report["verdict"] = experiment["verdict"]
        for side, tree in checkouts.items():
            require_checkout(tree, expected_shas[side], side)
        if args.prove:
            report.update(control_assessment(report["experiments"]))
    except (KeyboardInterrupt, OSError, RuntimeError, ValueError) as exc:
        report["error"] = type(exc).__name__ + ": " + str(exc)
        report["verdict"] = "not proven"
    save(args.output, report)
    print(report["verdict"], args.output)
    if "error" in report or (args.prove and report["verdict"] != "control passed"):
        return 2
    return int(report["verdict"] == "regression")


if __name__ == "__main__":
    sys.exit(main())
