"""The special test series for the store and the server's processes
(tk_f6cf2e16). Outside pytest and CI.

A scratch data root of invented chats, a scratch server over it, a load of
writes and reads drawn from the operator's usage profile, failures on a
schedule, and at the end the invariant: the live catalogue equals one built
from scratch from the files, and no acknowledged turn is lost.

    python scripts/perf/series.py --hours 1 --faults none --seed 7 --out OUT

Heavy runs go through the machine queue (scripts/verify.py queue). The load
(series_load.py) and the failures (series_faults.py) are separate modules;
without them the driver seeds a few invented chats itself and runs no load.
"""

from __future__ import annotations

import argparse
import json
import platform
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from collections.abc import Iterator
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "backend"))

from series_ctx import Ctx, Server, free_port  # noqa: E402

#: A failure the driver knows itself: nothing happens, the schedule is kept.
NO_FAULT = "none"
#: How often the server's memory is sampled.
RSS_SAMPLE_S = 60.0
#: Samples before this much of the run are its warm-up: left out of the slope.
RSS_WARMUP_S = 600.0
#: How long the load may take to stop after the run ends.
LOAD_STOP_TIMEOUT_S = 120.0
GIT_TIMEOUT_S = 10.0


def _optional(name: str):
    try:
        return __import__(name)
    except ImportError:
        return None


def _basic_seed(data: Path, chats: int, seed: int) -> None:
    """A few invented chats, written as the capture hook writes them."""
    sys.path.insert(0, str(ROOT / "backend"))
    from tests.conftest import make_chat

    rnd = random.Random(seed)
    for i in range(chats):
        turns = [(f"2026-12-0{1 + n % 6}T{(9 + n) % 24:02d}:00:00", f"invented question {i}.{n}", "an answer " * rnd.randint(1, 40))
                 for n in range(rnd.randint(2, 12))]
        make_chat(data, "series", f"cc-{0x5e000000 + i:08x}", turns)


def fault_order(names: list[str], rng: random.Random) -> Iterator[str]:
    """Each named fault once, in a seeded random order, before any comes
    again: a run of N faults covers the list it was given (a random pick per
    fault left some out of a short run)."""
    while names:
        yield from rng.sample(names, len(names))


def run(args: argparse.Namespace) -> dict[str, Any]:
    work = Path(args.work) if args.work else Path(tempfile.mkdtemp(prefix="sp-series-"))
    data = work / "data"
    data.mkdir(parents=True, exist_ok=True)
    rng = random.Random(args.seed)
    load_mod = _optional("series_load")
    faults_mod = _optional("series_faults")
    report: dict[str, Any] = {
        "platform": platform.platform(), "python": sys.version.split()[0],
        "commit": _commit(), "args": vars(args), "work": str(work),
        "load": "series_load" if load_mod else "none (module missing: seeded only)",
        "faults_module": "series_faults" if faults_mod else "none (module missing)",
        "faults": [], "started": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    seconds = args.hours * 3600
    if load_mod is not None:
        load_mod.seed_root(data, args.chats, args.seed)
    else:
        _basic_seed(data, args.chats, args.seed)
    server = Server(work, data, free_port())
    ctx = Ctx(work, data, server)
    started = time.monotonic()
    server.start()
    report["first_health_s"] = round(time.monotonic() - started, 1)

    stop = threading.Event()
    load_result: dict[str, Any] = {}
    load_thread = None
    if load_mod is not None:
        # plan() counts minutes of the imitated day; at --speed N they pass in 1/N of the wall time.
        # writers=--chats: the plan's chats are the seeded ones, so messages find recorded chats.
        plan = load_mod.plan(args.seed, seconds / 60 * args.speed, speed=args.speed, writers=args.chats)
        load_mod.save(plan, work / "plan.jsonl")

        def drive() -> None:
            load_result.update(load_mod.run(plan, data, server.url, stop, acked=ctx.acked_turns,
                                            env={"SP_CHAT_SIGNAL": "1", "SP_PORT": str(server.port),
                                                 "HOME": str(work / "home")}))

        load_thread = threading.Thread(target=drive, name="series-load", daemon=True)
        load_thread.start()

    rss: list[tuple[float, float, int]] = []
    sampling = threading.Thread(target=_sample_rss, args=(server, stop, started, rss), name="series-rss", daemon=True)
    sampling.start()
    report["checkpoints"] = []
    names = [n for n in args.faults.split(",") if n]
    order = fault_order(names, rng)
    end = started + seconds
    next_fault = started + args.every
    next_check = started + args.check_every if args.check_every > 0 else float("inf")
    while time.monotonic() < end:
        time.sleep(min(1.0, max(0.0, end - time.monotonic())))
        if time.monotonic() >= next_check:
            report["checkpoints"].append(_checkpoint(ctx, round(time.monotonic() - started, 1), _spared(faults_mod, data)))
            next_check = time.monotonic() + args.check_every
        if names and time.monotonic() >= next_fault:
            name = next(order)
            at = round(time.monotonic() - started, 1)
            if name == NO_FAULT or faults_mod is None:
                result = {"fault": name, "skipped": faults_mod is None and name != NO_FAULT}
            else:
                try:
                    result = faults_mod.run_fault(name, ctx, rng, server=server)
                except Exception as exc:  # noqa: BLE001 — a fault that breaks the driver is a finding
                    result = {"fault": name, "ok": False, "error": f"{type(exc).__name__}: {exc}"[:500]}
                # A fault leaves the server stopped: the load goes on against a new one.
                if server.proc is None or server.proc.poll() is not None:
                    server.start()
                # Every acknowledged write still visible after the fault.
                try:
                    result["visible"] = ctx.visible(_spared(faults_mod, data), f"fault-{int(at)}")
                except Exception as exc:  # noqa: BLE001 — a check that breaks is a finding
                    result["visible"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]}
            ctx.log({"fault": name, "at": at})
            report["faults"].append({"at_s": at, **result})
            next_fault = time.monotonic() + args.every

    stop.set()
    if load_thread is not None:
        load_thread.join(timeout=LOAD_STOP_TIMEOUT_S)
        report["load_result"] = {k: v for k, v in load_result.items() if k != "acked"}
    if server.proc is None or server.proc.poll() is not None:
        server.start()
    report["compare"] = ctx.compare("end")
    report["visible"] = ctx.visible(_spared(faults_mod, data), "end")
    report["health_s"] = list(server.health_s)
    report["rss_mb"] = _rss_summary(rss)
    # Turns a torn-file fault cut on purpose are not lost (series_faults.spared).
    report["lost"] = _lost(ctx, _spared(faults_mod, data))
    server.stop()
    report["seconds"] = round(time.monotonic() - started, 1)
    report["ok"] = (report["compare"]["equal"] and not report["lost"]
                    and all(f.get("ok", True) for f in report["faults"])
                    and all(c["equal"] for c in report["checkpoints"])
                    and report["visible"]["ok"]
                    and all(c["visible"]["ok"] for c in report["checkpoints"])
                    and all(f.get("visible", {}).get("ok", True) for f in report["faults"]))
    if not args.keep and report["ok"]:
        shutil.rmtree(work, ignore_errors=True)
    return report


def _spared(faults_mod: Any, data: Path) -> set[tuple]:
    """What a fault cut on purpose (series_faults.spared), or nothing."""
    return faults_mod.spared(data) if faults_mod is not None else set()


def _checkpoint(ctx: Ctx, at: float, spared: set[tuple] | None = None) -> dict[str, Any]:
    """The invariant in the middle of the load. The load does not pause, so
    a write can land between the live read-out and the cold build: a
    mismatch is asked once more, and only one that repeats counts."""
    first = ctx.compare(f"t{int(at)}")
    out: dict[str, Any] = {"at_s": at, "settled": first.get("settled"), "seconds": first.get("seconds"),
                           "visible": ctx.visible(spared or set(), f"t{int(at)}")}
    if first["equal"]:
        return {**out, "equal": True}
    second = ctx.compare(f"t{int(at)}-again")
    return {**out, "equal": second["equal"], "first": first, "second": second}


def _sample_rss(server: Server, stop: threading.Event, started: float, out: list[tuple[float, float, int]]) -> None:
    import psutil

    while not stop.wait(RSS_SAMPLE_S):
        try:
            if server.proc is not None and server.proc.poll() is None:
                out.append((time.monotonic() - started, psutil.Process(server.proc.pid).memory_info().rss / 1e6,
                            server.proc.pid))
        except (psutil.Error, OSError):
            pass


def _slope(points: list[tuple[float, float]]) -> float | None:
    """Least-squares slope of (seconds, MB) in MB per hour."""
    n = len(points)
    if n < 2:
        return None
    mt, mm = sum(t for t, _ in points) / n, sum(m for _, m in points) / n
    var = sum((t - mt) ** 2 for t, _ in points)
    return sum((t - mt) * (m - mm) for t, m in points) / var * 3600 if var else None


def _rss_summary(samples: list[tuple[float, float, int]]) -> dict[str, Any]:
    """Mean per hour of the run, and the slope in MB per hour per server
    process: a fault restarts the server, and a slope drawn across fresh
    processes says nothing about a leak. A process's first RSS_WARMUP_S are
    its warm-up and stay out; one too short for a slope is not counted."""
    if not samples:
        return {}
    hours: dict[int, list[float]] = {}
    lives: dict[int, list[tuple[float, float]]] = {}
    for t, mb, pid in samples:
        hours.setdefault(int(t // 3600), []).append(mb)
        lives.setdefault(pid, []).append((t, mb))
    slopes = []
    for points in lives.values():
        born = points[0][0]
        if (s := _slope([(t, m) for t, m in points if t - born >= RSS_WARMUP_S])) is not None:
            slopes.append((round(s, 1), round(points[-1][0] - born)))
    return {"samples": len(samples), "processes": len(lives), "first": round(samples[0][1], 1),
            "last": round(samples[-1][1], 1), "max": round(max(m for _, m, _ in samples), 1),
            "mean_by_hour": {h: round(sum(v) / len(v), 1) for h, v in hours.items()},
            "slope_mb_per_hour_per_process": [{"slope": s, "lived_s": life} for s, life in slopes]}


def _lost(ctx: Ctx, spared: set[tuple] | frozenset[tuple] = frozenset()) -> list[dict[str, str]]:
    """Acknowledged turns whose marker is not in their chat.md, but for the
    ones a torn-file fault cut on purpose (series_faults._SPARED)."""
    lost = []
    texts: dict[str, str] = {}
    for folder, sha, marker in ctx.acked():
        if not marker or (folder, sha) in spared:
            continue
        if folder not in texts:
            try:
                texts[folder] = (Path(folder) / "chat.md").read_text(encoding="utf-8", errors="replace")
            except OSError:
                texts[folder] = ""
        if marker not in texts[folder]:
            lost.append({"chat": folder, "marker": marker, "sha": sha})
    return lost


def _commit() -> str:
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True,
                              timeout=GIT_TIMEOUT_S).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _checks_line(report: dict[str, Any]) -> str:
    checks = report.get("checkpoints", [])
    bad = [c for c in checks if not c["equal"]]
    again = [c for c in checks if c["equal"] and "first" in c]
    faults = [f for f in report["faults"] if isinstance(f.get("compare"), dict)]
    fault_bad = [f for f in faults if f["compare"].get("equal") is False]
    return (f"invariant during the run: {len(checks) - len(bad)} of {len(checks)} checkpoints equal"
            f" ({len(again)} only on the second ask) · after faults: {len(faults) - len(fault_bad)} of {len(faults)} equal")


def _visible_line(report: dict[str, Any]) -> str:
    """Acknowledged writes the live server or a cold build does not show."""
    seen = [("end", report.get("visible") or {})]
    seen += [(f"t{int(c['at_s'])}", c.get("visible") or {}) for c in report.get("checkpoints", [])]
    seen += [(f"{f.get('fault')}@{int(f['at_s'])}", f.get("visible") or {}) for f in report["faults"] if "visible" in f]
    bad = [(name, v) for name, v in seen if not v.get("ok", True)]
    end = report.get("visible") or {}
    text = (f"acknowledged writes visible: {len(seen) - len(bad)} of {len(seen)} checks clean"
            f" ({end.get('writes', 0)} writes at the end)")
    for name, v in bad[:10]:
        miss = (v.get("missing_live") or []) + (v.get("missing_cold") or [])
        text += f"\n  {name}: {v.get('error') or json.dumps(miss[:5], ensure_ascii=False)}"
    return text


def _health_line(report: dict[str, Any]) -> str:
    h = sorted(report.get("health_s", []))
    if not h:
        return "health after start: -"
    return f"health after each start ({len(h)}): median {h[len(h) // 2]:.2f} s · max {h[-1]:.2f} s"


def _rss_line(report: dict[str, Any]) -> str:
    r = report.get("rss_mb") or {}
    if not r:
        return "server memory: no samples"
    slopes = r["slope_mb_per_hour_per_process"]
    slope = (", ".join(f"{x['slope']} MB/h over {x['lived_s']} s" for x in slopes) if slopes
             else f"none: no process lived {int(RSS_WARMUP_S)} s past its warm-up")
    return (f"server memory: {r['first']} → {r['last']} MB (max {r['max']}) over {r['processes']} processes;"
            f" slope per process: {slope}; by hour {r['mean_by_hour']}")


def _latency_line(report: dict[str, Any]) -> str:
    lat = (report.get("load_result") or {}).get("latency_ms") or {}
    if not lat:
        return "requests: -"
    parts = [f"{k.replace('poll ', '')} p95 {v.get('p95')}" for k, v in sorted(lat.items())]
    return "requests under load (ms): " + " · ".join(parts)


def summary(report: dict[str, Any]) -> str:
    c = report["compare"]
    lines = [
        f"series {'PASS' if report['ok'] else 'FAIL'} · {report['seconds']} s · {report['platform']} · {report['commit'][:9]}",
        f"load: {report['load']} · faults: {len(report['faults'])} ({report['faults_module']})"
        + (f" · plan per hour: {(report.get('load_result') or {}).get('plan_check')}"
           if (report.get("load_result") or {}).get("plan_check") else ""),
        f"invariant: {'equal' if c['equal'] else 'DIFFERENT'} over {c['relations']} relations, {c['rows']} rows"
        + ("" if c["equal"] else f" · after a full walk: {c.get('after_full_walk')} · saved: {c.get('saved', '-')}"),
        f"lost acknowledged turns: {len(report['lost'])}",
        _checks_line(report), _visible_line(report), _health_line(report), _rss_line(report), _latency_line(report),
    ]
    for d in c.get("differences", [])[:20]:
        lines.append(f"  {json.dumps(d, ensure_ascii=False)}")
    for f in report["faults"]:
        if not f.get("ok", True):
            lines.append(f"  fault failed: {json.dumps(f, ensure_ascii=False)[:300]}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--profile", default="day", help="the usage profile the load draws from (series_load)")
    ap.add_argument("--speed", type=float, default=1.0, help="the load runs this many times faster than real use")
    ap.add_argument("--hours", type=float, default=1.0)
    ap.add_argument("--faults", default=NO_FAULT, help=f"comma-separated names from series_faults, or {NO_FAULT}")
    ap.add_argument("--every", type=float, default=300.0, help="seconds between two faults")
    ap.add_argument("--check-every", type=float, default=300.0,
                    help="seconds between two checks of the invariant during the run (0: only at the end)")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--chats", type=int, default=51, help="invented chats in the scratch root")
    ap.add_argument("--work", help="the scratch folder (default: a new temporary one)")
    ap.add_argument("--keep", action="store_true", help="keep the scratch folder after a passing run")
    ap.add_argument("--out", type=Path, required=True, help="report.json and report.txt go here")
    args = ap.parse_args(argv)
    report = run(args)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "report.json").write_text(json.dumps(report, indent=1, default=str) + "\n", encoding="utf-8")
    text = summary(report)
    (args.out / "report.txt").write_text(text, encoding="utf-8")
    print(text, end="")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
