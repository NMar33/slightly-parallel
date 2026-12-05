"""Collect bounded, process-identified evidence for the private weekly soak."""

import json
import math
import statistics
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import TypedDict

import psutil

COUNTS = ("threads", "children", "fds_or_handles", "readers")
RSS = ("rss_bytes", "tree_rss_bytes")
METRICS = (*COUNTS, *RSS)
MAX_WINDOWS = 65
MAX_SAMPLES = 3600
SAMPLE_INTERVAL_S = 60.0
TAIL_S = 300
CALIBRATIONS = 3
PERSISTENT_CYCLES = 3
SUSPEND_TOLERANCE_S = 0.25
RSS_BOOTSTRAP_FLOOR = 1 << 20


class Window(TypedDict):
    name: str
    resting: bool
    duration_s: float
    started: float
    finished: float
    samples: list[dict]


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def _boot_offset(at):
    boot_clock = getattr(time, "CLOCK_BOOTTIME", None)
    read_clock = getattr(time, "clock_gettime", None)
    if boot_clock is None or read_clock is None:
        return None
    try:
        boot = read_clock(boot_clock)
    except OSError:
        return None
    after = time.monotonic()
    if after - at > SUSPEND_TOLERANCE_S:
        return None
    return boot - (at + after) / 2


class WeeklyEvidence:
    """Sample the supplied private PID without owning its lifetime."""

    def __init__(self, pid, raw_path, *, interval_s=SAMPLE_INTERVAL_S, reader_count=None):
        if not _finite(interval_s) or interval_s <= 0:
            raise ValueError("sampling interval must be finite and positive")
        self.pid = pid
        self.raw_path = Path(raw_path)
        with self.raw_path.open("x", encoding="utf-8"):
            pass
        self.interval_s = interval_s
        self.reader_count = reader_count
        self.windows: list[Window] = []
        self.missing: list[str] = []
        self._active = False

    def capture(self) -> dict:
        at = time.monotonic()
        row = {"at": at, "boot_minus_mono": _boot_offset(at), "pid": self.pid, "birth": None,
               **dict.fromkeys(METRICS)}
        try:
            process = psutil.Process(self.pid)
            row["birth"] = process.create_time()
            row["rss_bytes"] = process.memory_info().rss
            row["threads"] = process.num_threads()
            descriptors = getattr(process, "num_fds", None) or getattr(process, "num_handles", None)
            if descriptors is not None:
                row["fds_or_handles"] = descriptors()
            descendants = process.children(recursive=True)
            child_rss = []
            for child in descendants:
                try:
                    child_rss.append(child.memory_info().rss)
                except psutil.NoSuchProcess:
                    continue
            row["children"] = len(child_rss)
            row["tree_rss_bytes"] = row["rss_bytes"] + sum(child_rss)
            if self.reader_count is not None:
                row["readers"] = self.reader_count()
            if not process.is_running():
                row["birth"] = None
        except (psutil.Error, OSError, ValueError, NotImplementedError):
            pass
        return row

    def _sample(self, window):
        row = self.capture()
        with self.raw_path.open("a", encoding="utf-8") as raw:
            raw.write(json.dumps({"window": window["name"], **row}, allow_nan=False) + "\n")
        window["samples"].append(row)

    @contextmanager
    def window(self, name, duration_s):
        if (self._active or len(self.windows) >= MAX_WINDOWS or not _finite(duration_s)
                or duration_s < 2 * self.interval_s or duration_s / self.interval_s > MAX_SAMPLES - 3):
            raise ValueError("invalid weekly sampling window")
        started = time.monotonic()
        window: Window = {
            "name": name, "resting": name == "warmup" or name.startswith("rest-"),
            "duration_s": duration_s, "started": started, "finished": started, "samples": [],
        }
        stop = threading.Event()

        def collect():
            try:
                due = started + self.interval_s
                # The caller's closing sample owns the last cadence slot.
                last_interior = started + duration_s - self.interval_s / 2
                while due < last_interior and not stop.wait(max(0, due - time.monotonic())):
                    if len(window["samples"]) >= MAX_SAMPLES - 1:
                        self.missing.append(f"{name}: sample bound exceeded")
                        break
                    self._sample(window)
                    due += self.interval_s
                    now = time.monotonic()
                    if due < now:
                        due += math.ceil((now - due) / self.interval_s) * self.interval_s
            except (OSError, ValueError) as error:
                self.missing.append(f"{name}: sampler {type(error).__name__}")

        self._sample(window)
        self._active = True
        worker = threading.Thread(target=collect, name="weekly-resource-sampler", daemon=True)
        worker.start()
        try:
            yield
        finally:
            stop.set()
            worker.join()
            self._active = False
            self._sample(window)
            window["finished"] = time.monotonic()
            self.windows.append(window)

    def finish(self) -> dict:
        if self._active:
            raise RuntimeError("cannot finish an active sampling window")
        return {"windows": self.windows, "raw": str(self.raw_path), "missing": list(self.missing)}


def _expected_names(cycles):
    return ["warmup", *(name for index in range(1, cycles + 1) for name in (f"work-{index}", f"rest-{index}"))]


def _validate(windows, interval, rest, cycles, work):
    if (not isinstance(windows, list) or any(not isinstance(window, dict) for window in windows)
            or [window.get("name") for window in windows] != _expected_names(cycles)):
        return ["weekly window sequence incomplete"]
    tolerance = interval / 2
    missing = []
    identity = None
    previous_end = None
    boot_offset = None
    expected_work = work if work is not None else windows[1].get("duration_s")
    for window in windows:
        name = window["name"]
        started, finished, duration = (window.get("started"), window.get("finished"), window.get("duration_s"))
        rows = window.get("samples")
        if not all(_finite(value) for value in (started, finished, duration)) or duration < 2 * interval:
            missing.append(f"{name}: invalid window size")
            continue
        resting = name == "warmup" or name.startswith("rest-")
        if (abs(finished - started - duration) > tolerance or window.get("resting") is not resting
                or (name.startswith("rest-") and duration != rest) or (name == "warmup" and duration < rest)
                or (not resting and duration != expected_work)):
            missing.append(f"{name}: unexpected window size or type")
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            missing.append(f"{name}: invalid sample records")
            continue
        if previous_end is not None and not 0 <= started - previous_end <= tolerance:
            missing.append(f"{name}: gap or overlap between windows")
        previous_end = finished
        points = [row.get("at") for row in rows]
        expected_slots = math.floor(duration / interval) + 1
        if (not expected_slots <= len(points) <= MAX_SAMPLES
                or not all(_finite(value) for value in points)
                or not started <= points[0] <= started + tolerance
                or not finished - tolerance <= points[-1] <= finished
                or any(not 0 < second - first <= interval + tolerance for first, second in zip(points, points[1:]))
                or not set(range(expected_slots)).issubset(
                    int((point - started) / interval + 0.5) for point in points
                )):
            missing.append(f"{name}: incomplete regular samples")
        for row in rows:
            pid, birth = row.get("pid"), row.get("birth")
            if identity is None and type(pid) is int and pid > 0 and _finite(birth) and birth > 0:
                identity = (pid, birth)
            if identity is None or (pid, birth) != identity:
                missing.append(f"{name}: missing or changed process identity")
                break
        offsets = [row.get("boot_minus_mono") for row in rows]
        if sys.platform == "linux" and not all(_finite(offset) for offset in offsets):
            missing.append(f"{name}: missing suspend clock observations")
        if offsets and all(_finite(offset) for offset in offsets):
            if boot_offset is None:
                boot_offset = offsets[0]
            if any(abs(offset - boot_offset) > SUSPEND_TOLERANCE_S for offset in offsets):
                missing.append(f"{name}: system suspend detected")
        absent = [field for field in METRICS if any(
            not _finite(row.get(field)) or row[field] < 0 or (field in COUNTS and type(row[field]) is not int)
            for row in rows
        )]
        if absent:
            missing.append(f"{name}: missing samples for {', '.join(absent)}")
    return missing


def _tails(windows, rest, interval):
    width = min(TAIL_S, rest)
    # Each selected tail has the same number of scheduled observation intervals.
    count = max(2, math.ceil(width / interval))
    return [window["samples"][-count:] for window in windows if window["resting"]]


def _median_tails(tails, field):
    return [statistics.median(row[field] for row in tail) for tail in tails]


def _spread(tails, field):
    return max(max(row[field] for row in tail) - min(row[field] for row in tail) for tail in tails)


def _deltas(values):
    return [later - earlier for earlier, later in zip(values, values[1:])]


def _rises(values, noise):
    deltas = _deltas(values)
    return len(deltas) >= PERSISTENT_CYCLES and all(delta > noise for delta in deltas[-PERSISTENT_CYCLES:])


def _rss_signal(values, noise, upper):
    return (_rises(values, noise)
            and all(value > max(upper, values[0] + noise) for value in values[-PERSISTENT_CYCLES:]))


def assess_windows(windows, *, interval_s=SAMPLE_INTERVAL_S, rest_s=600.0, expected_cycles=6,
                   work_s=None, healthy_histories=(), repeat=None):
    """Judge equal-rest tails, with independent calibration and repeat for RSS."""
    if (not _finite(interval_s) or not _finite(rest_s) or interval_s <= 0 or rest_s < 2 * interval_s
            or not 1 <= expected_cycles <= (MAX_WINDOWS - 1) // 2
            or (work_s is not None and (not _finite(work_s) or work_s < 2 * interval_s))):
        raise ValueError("invalid weekly assessment dimensions")
    missing = _validate(windows, interval_s, rest_s, expected_cycles, work_s)
    if missing:
        return {"outcome": "incomplete", "reason": ", ".join(missing[:3]), "missing": missing,
                "baseline_eligible": False, "suspected": False, "persistent_growth": [], "metrics": {}}
    tails = _tails(windows, rest_s, interval_s)
    births = {windows[0]["samples"][0]["birth"]}
    controls = []
    for history in healthy_histories:
        if _validate(history, interval_s, rest_s, expected_cycles, work_s):
            continue
        birth = history[0]["samples"][0]["birth"]
        if birth not in births:
            births.add(birth)
            controls.append(_tails(history, rest_s, interval_s))
            if len(controls) == CALIBRATIONS:
                break
    repeat_tails = None
    if (repeat is not None and not _validate(repeat, interval_s, rest_s, expected_cycles, work_s)
            and repeat[0]["samples"][0]["birth"] not in births):
        repeat_tails = _tails(repeat, rest_s, interval_s)

    growth, ambiguous, metrics = [], [], {}
    suspected = False
    quiet = True
    for field in METRICS:
        values = _median_tails(tails, field)
        noise = _spread(tails[:1], field)
        eligibility_noise = noise
        if field in RSS:
            # Allow allocator/page fluctuations while accumulating independent controls.
            # The floor applies to calibration selection, not calibrated red evidence.
            eligibility_noise = max(noise, _spread(tails, field), RSS_BOOTSTRAP_FLOOR)
        quiet = quiet and not any(value - values[0] > eligibility_noise for value in values[1:])
        elevated = [value - values[0] > noise for value in values[1:]]
        confirmed = False
        field_suspected = False
        control_upper = None
        if field == "readers":
            # The same idle reader survives three equal rests, with no reader
            # fluctuation large enough to explain the residue.
            confirmed = len(elevated) >= PERSISTENT_CYCLES and all(elevated[-PERSISTENT_CYCLES:])
        elif field in COUNTS:
            confirmed = _rises(values, noise)
        elif len(controls) == CALIBRATIONS:
            control_medians = [_median_tails(control, field) for control in controls]
            control_noise = max(
                max(_spread(control, field), *map(abs, _deltas(medians)))
                for control, medians in zip(controls, control_medians)
            )
            control_upper = max(max(medians) for medians in control_medians) + control_noise
            noise = max(noise, control_noise)
            elevated = [value > control_upper for value in values[1:]]
            quiet = quiet and not any(elevated)
            field_suspected = _rss_signal(values, noise, control_upper)
            if field_suspected and repeat_tails is not None:
                repeat_noise = max(control_noise, _spread(repeat_tails[:1], field))
                confirmed = _rss_signal(_median_tails(repeat_tails, field), repeat_noise, control_upper)
        else:
            field_suspected = _rss_signal(values, eligibility_noise, values[0])
        suspected = suspected or field_suspected
        if confirmed:
            growth.append(field)
        elif any(elevated) or field_suspected or (field in RSS and len(controls) < CALIBRATIONS):
            ambiguous.append(field)
        metrics[field] = {"rest_medians": values, "cycle_deltas": _deltas(values), "noise": noise,
                          "eligibility_noise": eligibility_noise, "control_upper": control_upper}
    if growth:
        outcome, reason = "red", "persistent post-rest growth in " + ", ".join(growth)
    elif ambiguous:
        outcome = "not proven"
        reason = "insufficient RSS calibrations" if len(controls) < CALIBRATIONS else "unconfirmed post-rest changes"
        reason += " for " + ", ".join(ambiguous)
    else:
        outcome, reason = "green", "post-rest measurements remained within the observed noise"
    return {"outcome": outcome, "reason": reason, "missing": [], "persistent_growth": growth,
            "ambiguous": ambiguous, "baseline_eligible": quiet and not suspected, "suspected": suspected,
            "calibrations": len(controls), "repeat_available": repeat_tails is not None, "metrics": metrics}
