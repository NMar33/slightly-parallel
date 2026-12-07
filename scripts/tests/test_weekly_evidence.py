import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "perf"))
from weekly_evidence import WeeklyEvidence, assess_windows


def window(name, resting, start, source, *, samples=3, duration=2.0):
    return {
        "name": name, "resting": resting, "duration_s": duration,
        "started": start, "finished": start + duration,
        "samples": [dict(source, at=start + index) for index in range(samples)],
    }


def windows(before, *rests):
    trace = [window("warmup", True, 0, before)]
    for index, rest in enumerate(rests, 1):
        start = 4 * index - 2
        trace.extend((window(f"work-{index}", False, start, rest), window(f"rest-{index}", True, start + 2, rest)))
    return trace


def assess(trace, **kwargs):
    return assess_windows(trace, interval_s=1, rest_s=2, expected_cycles=3, **kwargs)


def quiet_histories():
    return [windows(*[healthy(birth)] * 4) for birth in (11, 12, 13)]


def healthy(birth=10.0):
    return {"pid": 123, "birth": birth, "threads": 2, "children": 0, "fds_or_handles": 5,
            "readers": 0, "boot_minus_mono": 0.0, "rss_bytes": 10 << 20, "tree_rss_bytes": 10 << 20}


@pytest.mark.parametrize("reason", ["restart", "missed cadence", "bunched samples", "rest size", "missing metric"])
def test_unusable_windows_are_incomplete(reason):
    snapshot = healthy()
    trace = windows(snapshot, snapshot, snapshot, snapshot)
    if reason == "restart":
        trace[-1]["samples"][-1]["birth"] = 11
    elif reason == "missed cadence":
        trace[-1]["samples"].pop(1)
    elif reason == "bunched samples":
        trace[-1]["samples"][1]["at"] -= 0.51
        trace[-1]["samples"][2]["at"] -= 0.02
    elif reason == "rest size":
        trace[-1]["duration_s"] = 3
    else:
        trace[-1]["samples"][0]["rss_bytes"] = None
    result = assess(trace)
    assert result["outcome"] == "incomplete"
    assert result["missing"]


def test_one_step_then_plateau_is_not_proven():
    snapshot = healthy()
    elevated = dict(snapshot, rss_bytes=30 << 20)
    result = assess(windows(snapshot, elevated, elevated, elevated), healthy_histories=quiet_histories())
    assert result["outcome"] == "not proven"


def test_quiet_return_is_green():
    trace = windows(healthy(), healthy(), healthy(), healthy())
    trace[1]["samples"][0]["children"] = 4
    clean = assess(trace, healthy_histories=quiet_histories())
    assert clean["outcome"] == "green"
    assert clean["baseline_eligible"]
    assert not clean["suspected"]


def test_real_held_memory_child_thread_and_fd_grow_each_cycle(tmp_path):
    sampler = WeeklyEvidence(os.getpid(), tmp_path / "resources.jsonl", interval_s=1, reader_count=lambda: 0)
    initial = sampler.capture()
    stop = threading.Event()
    threads = []
    children = []
    files = []
    retained = []
    observations = []
    try:
        for _ in range(3):
            # Touch each page so the allocation is visible in the sampled RSS.
            block = bytearray(12 << 20)
            block[::4096] = b"x" * (len(block) // 4096)
            retained.append(block)
            thread = threading.Thread(target=stop.wait)
            thread.start()
            threads.append(thread)
            children.append(subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE))
            files.append((tmp_path / f"held{len(files)}").open("w"))
            observations.append(sampler.capture())
    finally:
        stop.set()
        for thread in threads:
            thread.join()
        for child in children:
            child.terminate()
            child.communicate(timeout=5)
        for stream in files:
            stream.close()
    result = assess(windows(initial, *observations), healthy_histories=quiet_histories())
    assert result["outcome"] == "red"
    assert set(result["persistent_growth"]) == {"threads", "children", "fds_or_handles"}
    assert {"rss_bytes", "tree_rss_bytes"} <= set(result["ambiguous"])



def test_rss_needs_calibration_and_an_independent_confirming_repeat():
    def rise(birth):
        return windows(*(dict(healthy(birth), rss_bytes=(10 + index) << 20,
                               tree_rss_bytes=(10 + index) << 20) for index in range(4)))

    unconfirmed = assess(rise(10), healthy_histories=quiet_histories())
    assert unconfirmed["outcome"] == "not proven"
    assert unconfirmed["suspected"]
    assert not unconfirmed["baseline_eligible"]
    assert assess(rise(10), healthy_histories=quiet_histories(), repeat=rise(10))["outcome"] == "not proven"
    confirmed = assess(rise(10), healthy_histories=quiet_histories(), repeat=rise(20))
    assert confirmed["outcome"] == "red"
    assert set(confirmed["persistent_growth"]) == {"rss_bytes", "tree_rss_bytes"}


def test_reader_residual_can_confirm_a_leak_without_rss_histories():
    snapshot = healthy()
    leaked = dict(snapshot, readers=1)
    result = assess(windows(snapshot, leaked, leaked, leaked))
    assert result["outcome"] == "red"
    assert result["persistent_growth"] == ["readers"]


def test_window_writes_regular_raw_samples(tmp_path):
    import json

    interval = 0.02
    raw = tmp_path / "resources.jsonl"
    sampler = WeeklyEvidence(os.getpid(), raw, interval_s=interval, reader_count=lambda: 0)
    for name in ("warmup", "work-1", "rest-1"):
        with sampler.window(name, 5 * interval):
            time.sleep(5 * interval)
    evidence = sampler.finish()
    captured = [json.loads(line) for line in raw.read_text().splitlines()]
    assert len(captured) == sum(len(window["samples"]) for window in evidence["windows"])
    assert all(row["pid"] == os.getpid() and row["birth"] > 0 for row in captured)
    assert not evidence["missing"]



def test_suspend_keeps_monotonic_cadence_but_invalidates_soak():
    trace = windows(healthy(), healthy(), healthy(), healthy())
    for row in trace[-1]["samples"]:
        row["boot_minus_mono"] += 90
    result = assess(trace)
    assert result["outcome"] == "incomplete"
    assert any("suspend" in item for item in result["missing"])


def test_calibration_can_bootstrap_with_small_flat_rss_variation():
    snapshot = healthy()
    bumped = dict(snapshot, rss_bytes=snapshot["rss_bytes"] + (256 << 10),
                  tree_rss_bytes=snapshot["tree_rss_bytes"] + (256 << 10))
    result = assess(windows(snapshot, bumped, bumped, bumped))
    assert result["outcome"] == "not proven"
    assert result["baseline_eligible"]
    assert not result["suspected"]


def test_measured_healthy_controls_and_independent_held_rss_repeat(tmp_path):
    import json

    interval = 1
    duration = 6 * interval
    block_mib = 16
    program = """
import mmap
import sys

held = []
pulse = None
print("ready", flush=True)
for line in sys.stdin:
    command, amount = line.split()
    size = int(amount) << 20
    if command == "hold":
        block = bytearray(size)
        block[::4096] = b"x" * (size // 4096)
        held.append(block)
    elif command == "pulse":
        pulse = mmap.mmap(-1, size)
        pulse[::4096] = b"x" * (size // 4096)
    elif command == "clear":
        pulse.close()
        pulse = None
    print("ok", flush=True)
"""

    def measured(label, leak):
        process = subprocess.Popen([sys.executable, "-u", "-c", program],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            assert process.stdin is not None and process.stdout is not None
            assert process.stdout.readline().strip() == "ready"
            sampler = WeeklyEvidence(process.pid, tmp_path / f"{label}.jsonl",
                                     interval_s=interval, reader_count=lambda: 0)

            def command(name, amount=0):
                assert process.stdin is not None and process.stdout is not None
                process.stdin.write(f"{name} {amount}\n")
                process.stdin.flush()
                assert process.stdout.readline().strip() == "ok"

            trace = []
            with sampler.raw_path.open("a", encoding="utf-8") as raw:
                def phase(name, *, resting):
                    started = len(trace) * duration
                    samples = []
                    for index in range(7):
                        if name.startswith("work-") and index == 1:
                            command("hold", block_mib if leak else 0)
                        if name.startswith("rest-") and not leak:
                            if index == 1:
                                command("pulse", 4)
                            elif index == 3:
                                command("clear")
                        # Child state and metrics are real. Only placement on the
                        # cadence grid is scripted, after each child acknowledgement.
                        live = sampler.capture()
                        row = {**live, "measured_at": live["at"], "at": started + index * interval}
                        raw.write(json.dumps({"window": name, **row}) + "\n")
                        samples.append(row)
                    trace.append({"name": name, "resting": resting, "duration_s": duration,
                                  "started": started, "finished": started + duration, "samples": samples})

                phase("warmup", resting=True)
                for cycle in range(1, 4):
                    phase(f"work-{cycle}", resting=False)
                    phase(f"rest-{cycle}", resting=True)
            return trace
        finally:
            process.kill()
            process.communicate(timeout=5)

    def check(trace, **options):
        return assess_windows(trace, interval_s=interval, rest_s=duration,
                              expected_cycles=3, work_s=duration, **options)

    controls = [measured(f"control-{slot}", False) for slot in range(1, 4)]
    for control in controls:
        healthy_result = check(control)
        assert healthy_result["baseline_eligible"], healthy_result
        assert not healthy_result["suspected"], healthy_result

    candidate = measured("held-candidate", True)
    repeat = measured("held-repeat", True)
    identities = {(trace[0]["samples"][0]["pid"], trace[0]["samples"][0]["birth"])
                  for trace in (*controls, candidate, repeat)}
    assert len(identities) == 5
    unconfirmed = check(candidate, healthy_histories=controls)
    repeat_result = check(repeat, healthy_histories=controls)
    confirmed = check(candidate, healthy_histories=controls, repeat=repeat)

    assert unconfirmed["outcome"] == repeat_result["outcome"] == "not proven"
    assert unconfirmed["suspected"] and repeat_result["suspected"]
    assert confirmed["outcome"] == "red", confirmed
    assert confirmed["calibrations"] == 3 and confirmed["repeat_available"]
    assert set(confirmed["persistent_growth"]) == {"rss_bytes", "tree_rss_bytes"}
    for field in ("threads", "children", "fds_or_handles", "readers"):
        assert all(delta == 0 for report in (unconfirmed, repeat_result)
                   for delta in report["metrics"][field]["cycle_deltas"]), field

    def growth_mib(report, field):
        values = report["metrics"][field]["rest_medians"]
        return round((values[-1] - values[0]) / (1 << 20), 3)

    noise_mib = {field: round(confirmed["metrics"][field]["noise"] / (1 << 20), 3)
                 for field in ("rss_bytes", "tree_rss_bytes")}
    assert noise_mib["rss_bytes"] > 0, confirmed
    print(json.dumps({
        "reserved_and_touched_mib_total": 2 * 3 * block_mib,
        "measured_rss_growth_mib": [growth_mib(report, "rss_bytes")
                                   for report in (unconfirmed, repeat_result)],
        "noise_mib": noise_mib,
        "without_repeat": unconfirmed["outcome"],
        "with_independent_repeat": confirmed["outcome"],
    }, sort_keys=True))


@pytest.mark.parametrize(("candidate_above", "repeat_above", "outcome"), [
    (False, False, "green"),
    (False, True, "green"),
    (True, False, "not proven"),
    (True, True, "red"),
])
def test_rss_growth_must_exceed_healthy_level_in_candidate_and_repeat(candidate_above, repeat_above, outcome):
    def trace(birth, rests):
        return windows(*(dict(healthy(birth), rss_bytes=mib << 20, tree_rss_bytes=mib << 20)
                         for mib in (200, *rests)))

    controls = [trace(birth, [200] * 6) for birth in (11, 12, 13)]
    above, below = range(210, 261, 10), range(100, 151, 10)
    candidate = trace(10, above if candidate_above else below)
    repeat = trace(20, above if repeat_above else below)
    result = assess_windows(candidate, interval_s=1, rest_s=2, expected_cycles=6,
                            healthy_histories=controls, repeat=repeat)

    assert result["outcome"] == outcome
    assert result["suspected"] is candidate_above
    assert result["baseline_eligible"] is not candidate_above
    assert result["persistent_growth"] == (["rss_bytes", "tree_rss_bytes"] if outcome == "red" else [])


def test_calibrated_ceiling_includes_healthy_dispersion():
    def rss(mib, birth):
        return dict(healthy(birth), rss_bytes=mib << 20, tree_rss_bytes=mib << 20)

    controls = [windows(*[rss(level, index)] * 7) for index, level in ((11, 190), (12, 200), (13, 205))]
    for window_row in controls[-1]:
        window_row["samples"][-2].update(rss(201, 13))
        window_row["samples"][-1].update(rss(209, 13))
    # All three ending rests rise beyond the observed dispersion, but the
    # first is still below the dispersion-adjusted upper control level.
    values = (100, 150, 170, 190, 206, 216, 226)
    candidate, repeat = (windows(*(rss(value, birth) for value in values)) for birth in (10, 20))
    result = assess_windows(candidate, interval_s=1, rest_s=2, expected_cycles=6,
                            healthy_histories=controls, repeat=repeat)
    assert result["metrics"]["rss_bytes"]["control_upper"] == 213 << 20
    assert not result["suspected"]
    assert result["outcome"] == "not proven"
