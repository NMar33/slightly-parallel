#!/usr/bin/env python3
"""Run the fast terminal checks on one committed snapshot in a machine-local queue."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import errno
import hashlib
from http.client import HTTPException
import json
import math
import os
from pathlib import Path
from typing import Any, NamedTuple, cast
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
from threading import Event, Lock, Thread
import time
import urllib.error
import urllib.request

WINDOWS_QUEUE_POLL_S = 0.5
TASKKILL_TIMEOUT_S = 5
PROCESS_EXIT_TIMEOUT_S = 5
QUEUE_TIMEOUT_S = 45 * 60
MIN_AVAILABLE_MIB = 10240  # the operator, 5 Dec 2026: admit a run with more than 10 GiB free
# The order of waiting jobs (scripts/verify.py queue --priority, or VERIFY_PRIORITY):
# a publish step first, measurements last, one class in arrival order.
PRIORITIES = {"publish": 0, "normal": 1, "low": 2}
# A waiter moves up one class for every this many seconds it has waited, so a
# low job is never passed for ever.
PRIORITY_AGE_S = 15 * 60
# A first-in-line waiter whose memory floor is not met lets jobs that fit pass
# it for at most this long; then it holds the turn and nothing else starts
# until memory frees for it (or its own deadline ends its wait).
RESERVE_AFTER_S = 10 * 60
# The light lane: small checks beside the one heavy job. Its
# own lock (one light job at a time), its own scope: two CPUs the heavy
# scope never gets, 2 GiB, ten minutes; admitted with 4 GiB free (the job's
# two and two left for the screen). Only on the local Linux machine; elsewhere
# a light job takes the heavy lock, as every job did before.
LANES = ("heavy", "light")
LIGHT_LIMITS_CPUS, LIGHT_LIMITS_MIB, LIGHT_TASKS = 2, 2048, 256
LIGHT_FLOOR_MIB = 4096
LIGHT_MAX_S = 600
# The machine's test hub (project 114-2612-test-hub, docs/alloc-api.md; the
# operator, 7 Dec: «1, делим машину по измеренным ресурсам»). When it answers,
# a job takes a slot of its allocator instead of a lock and runs beside others
# while their CPU and memory fit (each job's memory + 2 GiB for the screen +
# 10%, the rest measured over the last minute: the hub's rule). Its scope is
# capped at what it declared, so the hub's sum holds. When the hub does not
# answer (3 s), or falls silent for a minute while a job waits, the lock, as
# before. VERIFY_HUB=0 takes the lock always.
HUB_TIMEOUT_S, HUB_POLL_S, HUB_BEAT_S, HUB_SILENT_S = 3, 3, 10, 60
# A heavy job's need when it declares none (VERIFY_NEED_CPUS, VERIFY_NEED_MIB):
# 119 jobs of this queue measured on 7 Dec, CPU p99 4.0 cores (pytest is held to
# four workers), memory peak at most 3.3 GiB. A light job: its lane's 2 and 2 GiB.
NEED_CPUS, NEED_MIB = 4, 4096
SCREEN_MIB = 2048
# The operator's rule (8 Dec): when the screen gets worse — less than 2 GiB
# available while a slot job runs — back to one heavy job at once. The job
# that sees it writes this mark; from then on every job takes the lock. The
# next job lifts the mark when the hub's samples show more than CALM_MIB
# available for CALM_S without a break, all after the last low reading; in
# doubt (no hub, old samples, a gap) it stays. By hand: verify.py hub-on.
SCREEN_GUARD_S = 1.0
CALM_MIB, CALM_S = 6144, 10 * 60
SAMPLE_AGE_S, SAMPLE_GAP_S = 30, 60
HISTORY_TIMEOUT_S = 1  # the hub itself shows `verify.py status`: a slow hub must not hold it up
# The only environment names the hub's answer may set or unset for a job
# (docs/alloc-api.md: HUB_LEASE, HUB_RUN_DIR, VERIFY_HUB_SLOT, SP_JUNIT_DIR,
# SP_E2E_RUN_ID, SP_E2E_DIST, SP_E2E_PORT …): a wrong answer stays harmless.
HUB_ENV_PREFIXES = ("HUB_", "VERIFY_", "SP_E2E_", "SP_DESKTOP_E2E_", "SP_JUNIT_", "PYTEST_")


def hub_off_mark() -> Path:
    return testhub.directory() / "hub-off"
# A waiter that took the lock out of turn gives it back and waits this long
# before it queues on the lock again.
YIELD_PAUSE_S = 0.2
PYTEST_TRACE_TIMEOUT_S = 300

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "backend"))
from backend.hookshared import AGENT_ID_LOOSE_RE, lock_file, lock_path, replace_file, session_key
from backend import testhub
sys.path.insert(0, str(REPO / "scripts"))
import queue_admit

WINDOWS = os.name == "nt"
def machine_lock_path() -> Path:
    if WINDOWS:
        import ctypes
        directory = ctypes.create_unicode_buffer(260)
        # CSIDL_LOCAL_APPDATA belongs to the account, independent of TEMP/TMP.
        if cast(Any, ctypes).windll.shell32.SHGetFolderPathW(None, 28, None, 0, directory):
            raise OSError("Cannot resolve the account's local application data directory")
        base = Path(directory.value)
    else:
        base = Path("/tmp")  # Preserve the existing Linux slot across all worktrees and TMPDIRs.
    return base / "slightly-parallel-terminal-verify.lock"


LOCK = machine_lock_path()
FAST_TERMINAL = (
    ("scroll.spec.ts", "the first wheel frame moves while terminal output is streaming"),
    ("paste.spec.ts", "a mouse selection writes|typing after a mouse drag|Shift-click extends|Ctrl\\+Shift\\+V pastes|the context menu pastes"),
    ("tabs.spec.ts", "Alt\\+N, Alt|Alt\\+W jumps"),
    ("tab-rename.spec.ts", "double-click renames"),
    ("tab-order.spec.ts", "dragging tabs saves"),
    ("tab-split.spec.ts", "opening a tab on the right"),
    ("msgmenu.spec.ts", "a right click on a reply in a narrow window"),
    ("sidebar-mode.spec.ts", "inward sidebar controls can be clicked"),
    ("layout.spec.ts", "Alt|Ctrl\\+Shift"),
)
DEPENDENCY_DIRS = ("frontend/node_modules", "desktop/node_modules", "backend/.venv")
FAST_PYTEST_WORKERS = min(4, getattr(os, "process_cpu_count", os.cpu_count)() or 1)
TERMINAL_LOGIC = "src/features/terminal"
Step = tuple[str, list[str], str, int]
Wave = tuple[str, tuple[Step, ...]]


@contextmanager
def machine_queue(path: Path = LOCK, deadline: float | None = None):
    """Hold an OS lock tied to this open file, even across PID reuse.

    The kernel releases it when the holder dies. Keep the lock file in place:
    unlinking it could let separate waiters lock different file objects.
    """
    with path.open("a+b") as lock:
        if lock.tell() == 0:
            lock.write(b"\0")
            lock.flush()
        lock.seek(0)
        def pause():
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("Timed out waiting for the machine test queue")
            time.sleep(WINDOWS_QUEUE_POLL_S)

        if WINDOWS:
            import msvcrt

            windows_locks = cast(Any, msvcrt)  # these functions exist on Windows
            while True:
                lock.seek(0)
                try:
                    windows_locks.locking(lock.fileno(), windows_locks.LK_NBLCK, 1)
                    break
                except OSError as error:
                    if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    pause()
        else:
            import fcntl

            if deadline is None:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            else:
                # Register with the same kernel wait queue as older launchers.
                # A polling lock attempt can lose every handoff to a later waiter.
                def expired(_signum, _frame):
                    raise TimeoutError("Timed out waiting for the machine test queue")

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Timed out waiting for the machine test queue")
                previous = signal.signal(signal.SIGALRM, expired)
                try:
                    signal.setitimer(signal.ITIMER_REAL, remaining)
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
                finally:
                    signal.setitimer(signal.ITIMER_REAL, 0)
                    signal.signal(signal.SIGALRM, previous)
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("Timed out waiting for the machine test queue")
        yield lock.fileno()


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def git(*args: str, cwd: Path = REPO) -> str:
    return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()


def link_dependencies(snapshot: Path) -> None:
    for lock in ("frontend/package-lock.json", "desktop/package-lock.json", "backend/requirements.lock"):
        if (snapshot / lock).read_bytes() != (REPO / lock).read_bytes():
            raise RuntimeError(f"{lock} differs from the installed checkout. Install that revision's dependencies first.")
    for name in DEPENDENCY_DIRS:
        src, dst = REPO / name, snapshot / name
        if not src.is_dir():
            raise RuntimeError(f"Missing {src}. Install project dependencies first.")
        if WINDOWS:
            subprocess.run(
                [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", "mklink", "/j", str(dst), str(src)],
                check=True,
                stdout=subprocess.DEVNULL,
            )
        else:
            dst.symlink_to(src, target_is_directory=True)


def terminal_args() -> list[str]:
    files = [file for file, _ in FAST_TERMINAL]
    titles = "|".join(f"(?:{re.escape(file)}.*(?:{pattern}))" for file, pattern in FAST_TERMINAL)
    return [*files, "--grep", titles]


def signal_process_group(pgid: int, sig: signal.Signals) -> None:
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        pass
    except PermissionError:
        # On macOS a group with only zombies can reject a follow-up signal.
        # A denial for a group with a live member still fails the cleanup.
        rows = subprocess.check_output(["ps", "-axo", "pgid=,state="],
                                       text=True, timeout=PROCESS_EXIT_TIMEOUT_S)
        for row in rows.splitlines():
            group, state = row.split()
            if int(group) == pgid and not state.startswith("Z"):
                raise


def stop_process(child: subprocess.Popen) -> None:
    if WINDOWS:
        try:
            subprocess.run(["taskkill", "/pid", str(child.pid), "/t", "/f"], check=False, timeout=TASKKILL_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            if child.poll() is None:
                child.kill()
    else:
        signal_process_group(child.pid, signal.SIGTERM)
        try:
            child.wait(timeout=PROCESS_EXIT_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            pass
        # The parent can already be gone while its descendants still run.
        signal_process_group(child.pid, signal.SIGKILL)
    child.wait(timeout=PROCESS_EXIT_TIMEOUT_S)


def run_step(command: list[str], cwd: Path, log: Path, env: dict[str, str], timeout: int, cancelled: Event) -> int:
    with log.open("wb") as output:
        child = subprocess.Popen(
            command, cwd=cwd, env=env, stdout=output, stderr=subprocess.STDOUT,
            start_new_session=not WINDOWS,
            creationflags=cast(Any, subprocess).CREATE_NEW_PROCESS_GROUP if WINDOWS else 0,
        )
        deadline = time.monotonic() + timeout
        try:
            while not cancelled.is_set() and (left := deadline - time.monotonic()) > 0:
                try:
                    code = child.wait(timeout=min(left, 0.25))
                    return code if code >= 0 else 128 - code
                except subprocess.TimeoutExpired:
                    pass
        except KeyboardInterrupt:
            stop_process(child)
            raise
        stop_process(child)
        return 130 if cancelled.is_set() else 124


def load() -> tuple[float, float, float] | None:
    return os.getloadavg() if hasattr(os, "getloadavg") else None


def test_counts(log: Path) -> dict[str, int]:
    counts = {}
    for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
        line = re.sub(r"\x1b\[[0-9;]*m", "", line).strip()
        if re.match(r"^(Tests\s+|=+\s*|\d+\s+(passed|failed|skipped)\b)", line):
            counts.update({label: int(number) for number, label in re.findall(r"(\d+) (passed|failed|skipped|deselected)\b", line)})
    return counts


def write_report(directory: Path, report: dict) -> None:
    pending = directory / "result.json.tmp"
    pending.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    pending.replace(directory / "result.json")


def run_waves(
    run_step: Callable[[Step], int],
    finish_wave: Callable[[str, int], None],
    waves: tuple[Wave, ...],
    jobs: int,
    cancelled: Event,
) -> int:
    def run_wave(name: str, steps: tuple[Step, ...]) -> int:
        code = 0
        for step in steps:
            if cancelled.is_set():
                return 130
            code = run_step(step) or code
        finish_wave(name, code)
        return code

    (first, *remaining) = waves
    first_code = run_wave(*first)
    if jobs == 1:
        return max([first_code, *(run_wave(*wave) for wave in remaining)])

    with ThreadPoolExecutor(max_workers=jobs) as pool:
        futures = [pool.submit(run_wave, *wave) for wave in remaining]
        try:
            return max([first_code, *(future.result() for future in futures)])
        except KeyboardInterrupt:
            cancelled.set()
            raise


def verify(sha: str, report_dir: Path, profile: str, jobs: int, queued_at: float) -> int:
    started_at = time.monotonic()
    workers = FAST_PYTEST_WORKERS if profile == "fast" else min(6, FAST_PYTEST_WORKERS)
    report: dict = {
        "run_id": report_dir.name, "family": "test",
        "sha": sha, "profile": profile, "status": "running", "load_start": load(),
        "queue_seconds": round(started_at - queued_at, 2),
        "pytest_workers": workers, "steps": {},
    }
    if profile == "waves":
        report.update(jobs=jobs, waves={})
    lock = Lock()
    cancelled = Event()
    snapshot = report_dir / "worktree"
    write_report(report_dir, report)
    try:
        npm = shutil.which("npm.cmd" if WINDOWS else "npm")
        if not npm:
            raise RuntimeError("npm is not on PATH.")
        node = shutil.which("node")
        if not node:
            raise RuntimeError("node is not on PATH.")
        git("worktree", "add", "--detach", str(snapshot), sha)
        link_dependencies(snapshot)
        port = free_port()
        report["port"] = port
        env = {key: value for key, value in os.environ.items() if not key.startswith("SP_")}
        env.update(SP_E2E_NO_BUILD="1", SP_DESKTOP_E2E_PORT=str(port))
        # Linux always uses its own headless display for this quick profile.
        if sys.platform.startswith("linux"):
            env["SP_E2E_HEADLESS"] = "1"
        python = snapshot / "backend" / ".venv" / ("Scripts/python.exe" if WINDOWS else "bin/python")
        build = ("build", [node, "node_modules/vite/bin/vite.js", "build"], "frontend", 240)
        vitest = ("vitest", [npm, "test"], "frontend", 240)
        pytest = ("pytest", [
            str(python), "-m", "pytest", "-o", "addopts=", "-q",
            "-n", str(workers), "--dist", "loadfile",
            "-m", "not heavy and not slow", "--durations", "15",
        ], "backend", 480)
        electron = ("electron", [node, "e2e/run.mjs", *terminal_args(), "--output", str(report_dir / "electron-artifacts")], "desktop", 240)

        def run(step: Step) -> int:
            name, command, folder, limit = step
            log = report_dir / f"{name}.log"
            started = time.monotonic()
            code = run_step(command, snapshot / folder, log, env, limit, cancelled)
            finished = time.monotonic()
            result = {
                "exit_code": code, "seconds": round(finished - started, 2), "log": log.name,
                "started_seconds": round(started - started_at, 2),
                "finished_seconds": round(finished - started_at, 2), "load": load(),
            }
            if name != "build":
                result.update(test_counts(log))
            with lock:
                if name == "build" and code == 0:
                    index = snapshot / "frontend" / "dist" / "index.html"
                    report["index_sha256"] = hashlib.sha256(index.read_bytes()).hexdigest()
                elif name != "build":
                    report.setdefault("first_test_result_seconds", result["finished_seconds"])
                report["steps"][name] = result
                write_report(report_dir, report)
                print(f"{name}: {code} · {log}", flush=True)
            return code

        def finish_wave(name: str, code: int) -> None:
            with lock:
                report["waves"][name] = {
                    "exit_code": code, "finished_seconds": round(time.monotonic() - started_at, 2),
                }
                write_report(report_dir, report)

        code = run(build)
        if code == 0 and profile == "waves":
            unit = [npm, "test", "--", "--maxWorkers=3", "--minWorkers=1"]
            waves = (
                ("terminal_logic", (("vitest-terminal", [*unit, TERMINAL_LOGIC], "frontend", 120),)),
                ("terminal_window", (electron,)),
                ("remaining_logic", (("vitest-remaining", [*unit, "--exclude", f"{TERMINAL_LOGIC}/**"], "frontend", 240), pytest)),
            )
            code = run_waves(run, finish_wave, waves, jobs, cancelled)
        elif code == 0:
            for step in (vitest, pytest, electron):
                if code := run(step):
                    break
        report.update(status="passed" if code == 0 else "failed", exit_code=code)
        return code
    except KeyboardInterrupt:
        report.update(status="cancelled", exit_code=130)
        return 130
    except Exception as error:
        report.update(status="error", error=str(error))
        raise
    finally:
        report["elapsed_seconds"] = round(time.monotonic() - started_at, 2)
        report["load_finish"] = load()
        write_report(report_dir, report)
        if snapshot.exists():
            if WINDOWS:
                # Remove directory junctions themselves before Git walks the worktree.
                for name in DEPENDENCY_DIRS:
                    linked = snapshot / name
                    if linked.exists():
                        linked.rmdir()
            git("worktree", "remove", "--force", str(snapshot))


def queue_timeout(value: str) -> float:
    try:
        seconds = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("timeout must be a positive number of seconds") from None
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("timeout must be a positive number of seconds")
    return seconds


def queued_env(command: list[str], timeout: float) -> dict[str, str]:
    env = os.environ.copy()
    executable = Path(command[0]).stem.lower()
    if executable in {"pytest", "py.test"} or command[1:3] == ["-m", "pytest"]:
        # Pytest's built-in per-test watchdog also runs inside xdist workers.
        # Leave time for its stderr dump before the process group is stopped.
        trace_after = min(PYTEST_TRACE_TIMEOUT_S, timeout / 4)
        addopts = env.get("PYTEST_ADDOPTS", "")
        env["PYTEST_ADDOPTS"] = f"{addopts} -o faulthandler_timeout={trace_after:g}".strip()
    return env


def setting(name: str, default: int, minimum: int = 1) -> int:
    value = int(os.environ.get("VERIFY_" + name, default))
    if value < minimum:
        raise ValueError(f"VERIFY_{name} must be at least {minimum}")
    return value


def available_mib() -> int:
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) // 1024
    raise RuntimeError("Cannot read MemAvailable. The test hub cannot admit this run.")


def wait_for_memory(deadline: float, entry: Path | None = None, threshold: int | None = None) -> bool:
    threshold = setting("MIN_AVAILABLE_MIB", MIN_AVAILABLE_MIB) if threshold is None else threshold
    announced = False
    while True:
        available = available_mib()
        if time.monotonic() >= deadline:
            raise TimeoutError("Memory admission timed out")
        if available > threshold:
            return announced
        if not announced:
            print(f"Waiting for memory: {available} MiB available, need more than {threshold} MiB", flush=True)
            if entry is not None:
                testhub.update(entry, status="waiting for memory")
            announced = True
        time.sleep(min(1, max(0, deadline - time.monotonic())))


def scope_prefix() -> str:
    key = hashlib.sha256(os.fsencode(LOCK.resolve())).hexdigest()[:16]
    return f"sp-test-hub-{key}"


def scope_name(pid: int | None = None, started: str | None = None) -> str:
    """The job's own scope: one per waiter (its pid and the kernel's start
    time), so a job never stops another's scope. Older launchers use the
    bare prefix, which only they stop."""
    pid = os.getpid() if pid is None else pid
    started = process_started(pid) if started is None else started
    return f"{scope_prefix()}-{pid}-{started or 0}.scope"


def stale_scopes() -> list[str]:
    """Scopes of this queue whose waiter is gone (a killed launcher can
    leave a whole scope, even setsid children)."""
    out = subprocess.run(["systemctl", "--user", "list-units", "--type=scope", "--all", "--plain", "--no-legend",
                          f"{scope_prefix()}-*"], capture_output=True, text=True, env={**os.environ, "LC_ALL": "C"})
    if out.returncode:
        raise RuntimeError(out.stderr.strip() or f"systemctl exited {out.returncode}")
    stale = []
    for line in out.stdout.splitlines():
        unit = line.split()[0] if line.split() else ""
        match = re.fullmatch(re.escape(scope_prefix()) + r"-(\d+)-(\d+)\.scope", unit)
        if match and process_started(int(match[1])) != match[2]:
            stale.append(unit)
    return stale


def prepare_scopes() -> bool:
    """Only start a guardian when the user manager can inspect and stop scopes."""
    try:
        for unit in stale_scopes():
            stop_scope(unit)
    except (OSError, RuntimeError) as error:
        print(f"Cannot prepare the test scope: {error}", file=sys.stderr, flush=True)
        return False
    return True


def local_linux() -> bool:
    return sys.platform == "linux" and os.environ.get("GITHUB_ACTIONS") != "true"


class ResourceLimits(NamedTuple):
    cpus: int
    memory_mib: int
    swap_mib: int
    pids: int


def hub_url() -> str:
    return os.environ.get("VERIFY_HUB_URL", "http://127.0.0.1:8160")


def resource_limits(available_cpus: int, lane: str = "heavy") -> ResourceLimits:
    if lane == "slot":
        # A hub slot: what the job declared, not the heavy lane's 10 GiB.
        return ResourceLimits(min(setting("SLOT_CPUS", NEED_CPUS), available_cpus), setting("SLOT_MIB", NEED_MIB),
                              0, setting("TASKS", 1024))
    if lane == "light":
        return ResourceLimits(min(LIGHT_LIMITS_CPUS, available_cpus), LIGHT_LIMITS_MIB, 0, LIGHT_TASKS)
    return ResourceLimits(min(setting("CPUS", 12), available_cpus), setting("MEMORY_MIB", 10240),
                          setting("SWAP_MIB", 0, 0), setting("TASKS", 1024))


def lane_cores(lane: str) -> list[int]:
    """The heavy scope takes the first cores (one spare kept, as before);
    the light scope the last two, which the heavy one does not get when the
    machine has two more than it takes (14 here: heavy 0-11, light 12-13)."""
    # Only the local Linux machine runs scoped jobs (local_linux); os has no
    # sched_getaffinity on macOS and Windows, so never reach it there.
    affinity = getattr(os, "sched_getaffinity", None)
    cores = sorted(affinity(0)) if affinity else list(range(os.cpu_count() or 1))
    if lane == "light":
        return cores[-min(LIGHT_LIMITS_CPUS, len(cores)):]
    if lane == "slot":
        return cores  # the hub counts the sum, not core numbers; the quota holds the job
    return cores[:resource_limits(max(1, len(cores) - 1)).cpus]


def scoped_command(command: list[str], timeout: float, lane: str = "heavy",
                   limits: ResourceLimits | None = None) -> list[str]:
    cores = lane_cores(lane)
    limits = limits or resource_limits(len(cores), lane)
    return ["systemd-run", "--user", "--scope", "--collect", "--quiet", "--unit", scope_name(),
            "-p", f"MemoryMax={limits.memory_mib}M",
            "-p", f"MemorySwapMax={limits.swap_mib}M",
            "-p", f"CPUQuota={limits.cpus * 100}%", "-p", f"TasksMax={limits.pids}",
            "-p", f"RuntimeMaxSec={math.ceil(timeout) + PROCESS_EXIT_TIMEOUT_S}",
            "-p", "TimeoutStopSec=2s", "-p", "OOMPolicy=kill",
            "--", sys.executable, str(Path(__file__).resolve()), "_scope_exec",
            ",".join(map(str, cores if lane == "slot" else cores[:limits.cpus])), *command]


def current_cgroup() -> Path:
    relative = Path("/proc/self/cgroup").read_text().split("0::")[-1].strip()
    return Path("/sys/fs/cgroup") / relative.lstrip("/")


def scope_exec(cpus: str, command: list[str]) -> None:
    """Check the actual controller files before executing any workload."""
    group = current_cgroup()
    if group.name != os.environ["VERIFY_SCOPE_NAME"]:
        raise RuntimeError("Test command did not enter its systemd scope")
    cpuset = {int(cpu) for cpu in cpus.split(",")}
    quota, period = (group / "cpu.max").read_text().split()
    limits = resource_limits(len(cpuset), os.environ.get("VERIFY_LANE_RUN", "heavy"))
    maxima = {"memory.max": limits.memory_mib * 2**20, "memory.swap.max": limits.swap_mib * 2**20,
              "pids.max": limits.pids}
    for filename, maximum in maxima.items():
        actual = (group / filename).read_text().strip()
        if actual == "max" or int(actual) > maximum:
            raise RuntimeError(f"Missing kernel limit {filename}")
    if quota == "max" or int(quota) > len(cpuset) * int(period):
        raise RuntimeError("Missing kernel CPU quota")
    os.sched_setaffinity(0, cpuset)
    try:
        entry = os.environ.get("VERIFY_HUB_ENTRY")
        deadline = float(os.environ["VERIFY_ADMIT_DEADLINE"])
        while True:
            if entry:
                testhub.update(Path(entry), status="running", workload_pid=os.getpid(), unit=group.name)
            if not wait_for_memory(deadline, Path(entry) if entry else None,
                                   int(os.environ.get("VERIFY_FLOOR_MIB", MIN_AVAILABLE_MIB))):
                break
    except TimeoutError as error:
        print(error, file=sys.stderr)
        raise SystemExit(124) from error
    os.execvpe(command[0], command, os.environ)


def stop_scope(unit: str | None = None) -> None:
    # A killed launcher can leave an entire scope (even setsid children).
    # A job stops its own scope name and the scopes of dead waiters, never a
    # live job's. A missing unit is normal.
    result = subprocess.run(["systemctl", "--user", "stop", unit or scope_name()],
                            capture_output=True, text=True, env={**os.environ, "LC_ALL": "C"})
    if result.returncode and "not loaded" not in result.stderr and "not found" not in result.stderr:
        raise RuntimeError(result.stderr.strip())


def guarded_run(lock: int, entry: Path, env: dict[str, str], launch: list[str], timeout: float) -> int:
    # The guardian owns both the bootstrap child and a duplicate of the acquired flock.
    read_fd, write_fd = os.pipe()
    try:
        env["VERIFY_DOCKER_RECEIPT"] = str(entry.with_suffix(".docker"))
        guardian = subprocess.Popen(
            [sys.executable, str(REPO / "scripts/docker_slot.py"), str(lock), str(read_fd), str(timeout), *launch],
            env=env, pass_fds=(lock, read_fd), start_new_session=True,
        )
    except BaseException:
        os.close(write_fd)
        raise
    finally:
        os.close(read_fd)
    try:
        return guardian.wait()
    finally:
        os.close(write_fd)
        guardian.wait()


class Ticket(NamedTuple):
    path: Path
    pid: int
    started: str
    priority: str
    arrived: float
    floor: int


def lane_lock(lane: str = "heavy") -> Path:
    """The lock a lane's jobs take: the machine's lock for heavy jobs (the
    one older launchers take), a second one beside it for light jobs."""
    return LOCK if lane == "heavy" else LOCK.with_name(LOCK.name.removesuffix(".lock") + "-light.lock")


def tickets_dir(lane: str = "heavy") -> Path:
    lock = lane_lock(lane)
    return lock.with_name(lock.name + ".waiting")


def process_started(pid: int) -> str:
    """The kernel's start time of a process: a ticket stays valid only for
    the process that wrote it, not for a later one with the same pid. A
    killed process its parent has not reaped yet (state Z) counts as gone."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    except (OSError, IndexError):
        return ""
    return "" if fields[0] in ("Z", "X") or len(fields) < 20 else fields[19]


def write_ticket(priority: str, floor: int, lane: str = "heavy") -> Ticket:
    directory = tickets_dir(lane)
    directory.mkdir(exist_ok=True)
    pid = os.getpid()
    ticket = Ticket(directory / f"{pid}.json", pid, process_started(pid), priority, time.time(), floor)
    temporary = ticket.path.with_suffix(".tmp")
    temporary.write_text(json.dumps({"pid": pid, "started": ticket.started, "priority": priority,
                                     "arrived": ticket.arrived, "floor": floor}))
    temporary.replace(ticket.path)
    return ticket


def live_tickets(lane: str = "heavy") -> list[Ticket]:
    """Every waiter that is still alive; a dead waiter's ticket is removed."""
    out = []
    for path in sorted(tickets_dir(lane).glob("*.json")):
        try:
            data = json.loads(path.read_text())
            ticket = Ticket(path, int(data["pid"]), str(data["started"]), str(data["priority"]),
                            float(data["arrived"]), int(data["floor"]))
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if ticket.priority not in PRIORITIES or not ticket.started or process_started(ticket.pid) != ticket.started:
            path.unlink(missing_ok=True)
            continue
        out.append(ticket)
    return out


def rank(ticket: Ticket, now: float) -> tuple[int, float, int]:
    aged = int(max(0.0, now - ticket.arrived) // PRIORITY_AGE_S)
    return max(0, PRIORITIES[ticket.priority] - aged), ticket.arrived, ticket.pid


def next_turn(tickets: list[Ticket], available: int, now: float) -> Ticket | None:
    """The waiter that may take the lock now: the first in order whose memory
    floor is met; the first in order regardless, once it has been passed for
    RESERVE_AFTER_S; nobody when no waiter's floor is met."""
    ordered = sorted(tickets, key=lambda t: rank(t, now))
    if not ordered:
        return None
    first = ordered[0]
    if available <= first.floor and now - first.arrived >= RESERVE_AFTER_S:
        return first
    return next((t for t in ordered if available > t.floor), None)


@contextmanager
def queue_turn(ticket: Ticket, deadline: float, entry: Path | None = None, lane: str = "heavy"):
    """Hold the machine lock once this waiter's turn has come and its memory
    floor is met.

    A waiter whose floor is not met waits without touching the lock, so a job
    that fits can pass one that does not. A waiter that fits queues on the
    same lock as machine_queue and stays in the kernel's queue until it has
    it, so it keeps its place among launchers of older versions. With the
    lock in hand it checks the order again: when a waiter that outranks it
    (or a reserved one) is waiting, or memory fell, it gives the lock back,
    pauses and queues again."""
    status = ""
    def show(wanted: str, available: int) -> None:
        nonlocal status
        if wanted == status:
            return
        status = wanted
        if wanted == "waiting for memory":
            print(f"Waiting for memory: {available} MiB available, need more than {ticket.floor} MiB", flush=True)
        if entry is not None:
            testhub.update(entry, status=wanted)
    while True:
        if time.monotonic() >= deadline:
            raise TimeoutError("Timed out waiting for the machine test queue")
        available = available_mib()
        if available <= ticket.floor:
            show("waiting for memory", available)
            time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
            continue
        chosen = next_turn(live_tickets(lane), available, time.time())
        if chosen is not None and chosen.pid != ticket.pid and available <= chosen.floor:
            # A reserved waiter holds the turn: nothing else may start.
            show("queued", available)
            time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
            continue
        show("queued", available)
        with machine_queue(lane_lock(lane), deadline) as lock:
            available = available_mib()
            chosen = next_turn(live_tickets(lane), available, time.time())
            if available > ticket.floor and chosen is not None and chosen.pid == ticket.pid:
                ticket.path.unlink(missing_ok=True)
                yield lock
                return
        time.sleep(YIELD_PAUSE_S)  # out of turn: the lock went back to the queue


def hub_call(path: str, body: dict | None, timeout: float = HUB_TIMEOUT_S) -> dict | None:
    """POST to the machine's test hub (GET without a body); None when it does
    not answer or refuses (a refusal is no slot: the lock decides)."""
    if path in ("/api/slots/request", "/api/admit"):
        body = {**(body or {}), **hub_identity()}
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(hub_url() + path, data=data, method="GET" if body is None else "POST",
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            answer = json.loads(response.read())
            return answer if isinstance(answer, dict) else None
    except (OSError, ValueError, HTTPException):  # refused, timed out, interrupted, or not JSON
        return None


def hub_kind(command: list[str]) -> str:
    name = Path(command[0]).name
    if command[1:3] == ["-m", "pytest"] or name in ("pytest", "py.test"):
        return "pytest"
    words = command[1:4]
    if any("e2e" in w or "playwright" in w for w in words):
        return "e2e"
    return "build" if "build" in words else "script"


# Identity fields shared with the hub's intercept client (WHO_ENV).
HUB_WHO_ENV = ("SP_AGENT_ID", "SP_TERMINAL", "VERIFY_OWNER", "CLAUDE_CODE_SESSION_ID",
               "CODEX_THREAD_ID", "OPENCODE", "OPENCODE_CLIENT")
HUB_PARENT_LIMIT = 8


def hub_identity(proc: Path = Path("/proc")) -> dict:
    # A test harness may have cleared its environment since exec. Recover
    # just the identity fields, with current values taking precedence.
    who = {}
    try:
        for item in (proc / "self" / "environ").read_bytes().split(b"\0"):
            key, _, value = item.partition(b"=")
            name = os.fsdecode(key)
            if name in HUB_WHO_ENV and value:
                who[name] = value.decode("utf-8", "replace")[:200]
    except OSError:
        pass
    who.update({name: os.environ[name][:200] for name in HUB_WHO_ENV if os.environ.get(name)})
    result: dict[str, Any] = {"who": who}
    if terminal := who.get("SP_TERMINAL"):
        result["terminal_id"] = terminal
    candidates = [who.get("SP_AGENT_ID", "")]
    for variable, tool, prefix in (("CLAUDE_CODE_SESSION_ID", "claude-code", "cc"),
                                   ("CODEX_THREAD_ID", "codex", "codex")):
        if session := who.get(variable):
            candidates.append(f"{prefix}-{session_key(tool, session)}")
    for candidate in candidates:
        if AGENT_ID_LOOSE_RE.fullmatch(candidate):
            result["agent_id"] = candidate
            return result
    # A process name can identify the chat application but not its session.
    chain, pid = [], os.getppid()
    for _ in range(HUB_PARENT_LIMIT):
        if pid <= 1:
            break
        try:
            stat = (proc / str(pid) / "stat").read_bytes()
            name, fields = stat.split(b"(", 1)[1].rsplit(b")", 1)
            parent = int(fields.split()[1])
        except (OSError, ValueError, IndexError):
            break
        chain.append([pid, name.decode("utf-8", "replace")])
        pid = parent
    if chain:
        result["chain"] = chain
    return result


def read_mark() -> dict | None:
    """The screen guard's mark; None when there is none, {} when it cannot be read."""
    try:
        row = json.loads(hub_off_mark().read_text(encoding="utf-8"))
        time.localtime(float(row["at"]))
        float(row.get("last_low", row["at"]))
        return row
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        return {}


@contextmanager
def mark_lock():
    """Held while the mark is written or lifted, so a lift never removes a newer low reading."""
    mark = hub_off_mark()
    mark.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with lock_file(lock_path(mark)) as (_, held):
        if not held:
            raise TimeoutError("the screen guard's mark is locked")
        yield


def screen_guard(stop: Event, job: dict) -> None:
    """While a slot job runs: when less than SCREEN_MIB is available, mark
    the bridge off (the operator's rule) and log it; each later low reading
    renews the mark's time."""
    while not stop.wait(SCREEN_GUARD_S):
        try:
            available = available_mib()
            if available >= SCREEN_MIB:
                continue
            now = time.time()
            with mark_lock():
                mark = hub_off_mark()
                known = read_mark()
                row = {**(known or {"at": now, "available_mib": available, **job}), "last_low": now}
                fresh = mark.with_name("hub-off.tmp")
                fresh.write_text(json.dumps(row), encoding="utf-8")
                replace_file(fresh, mark)
        except (OSError, RuntimeError):
            continue
        if not known:
            testhub.log("screen-guard", **job, available_mib=available)
            print(f"Only {available} MiB available: the queue goes back to one heavy job at a time until memory "
                  f"is calm (or: python3 scripts/verify.py hub-on)", file=sys.stderr, flush=True)


def calm_seconds(last_low: float) -> float | str:
    """For how long, up to now and after ``last_low``, the hub's samples have
    all been above CALM_MIB; or, in words, why they cannot tell. A sample
    without a memory reading counts as missing."""
    answer = hub_call("/api/machine?hours=0.25", None, timeout=HISTORY_TIMEOUT_S)
    if answer is None:
        return "the hub does not answer, cannot tell if memory is calm"
    unclear = "the hub's memory samples cannot tell yet"
    try:
        total = float(answer["now"]["mem_total_mib"])
        series = answer["series"]
        samples = sorted(((float(ts), total * (1 - float(used) / 100))
                          for ts, used in zip(series["ts"], series["mem_used_pct"], strict=True) if used is not None),
                         reverse=True)
    except (KeyError, TypeError, ValueError):
        return unclear
    if not samples or not -SAMPLE_GAP_S <= time.time() - samples[0][0] <= SAMPLE_AGE_S:
        return unclear
    newest = since = samples[0][0]
    for ts, available in samples:
        if ts <= last_low or not available > CALM_MIB:
            break
        if since - ts > SAMPLE_GAP_S:
            return unclear
        since = ts
    return newest - since


def slots_off(lift: bool = False) -> str:
    """Why the hub's slots are off, one line; empty when they are on. With
    ``lift``, a mark the machine has been calm after for CALM_S is removed."""
    mark = read_mark()
    if mark is None:
        return ""
    if not mark:
        return "Slots OFF: the screen guard's mark cannot be read (remove with: python3 scripts/verify.py hub-on)"
    calm = calm_seconds(float(mark.get("last_low", mark["at"])))
    if lift and not isinstance(calm, str) and calm >= CALM_S:
        try:
            with mark_lock():
                if read_mark() == mark:
                    hub_off_mark().unlink()
                    testhub.log("screen-guard-lifted", since=mark["at"], calm_s=round(calm))
                    print("The test hub's slots are on again: memory has been calm", flush=True)
                    return ""
        except OSError:  # the mark stays: the next job looks again
            pass
    known = calm if isinstance(calm, str) else (
        f"above {CALM_MIB // 1024} GiB for {min(calm, CALM_S) // 60:.0f} of {CALM_S // 60} min")
    since = time.strftime("%H:%M", time.localtime(float(mark["at"])))
    return f"Slots OFF since {since} ({mark.get('available_mib')} MiB); {known}"


def hub_command(command: list[str], timeout: float, priority: str, lane: str, deadline: float) -> int | None:
    """Run the job in a slot of the machine's test hub, in its own scope capped
    at its declared need; None when the hub does not answer, refuses, or ends
    the request before a grant (the lock decides, as before)."""
    cpus, mib = ((LIGHT_LIMITS_CPUS, LIGHT_LIMITS_MIB) if lane == "light"
                 else (setting("NEED_CPUS", NEED_CPUS), setting("NEED_MIB", NEED_MIB)))
    described = testhub.describe(command)
    req = {
        "cpu": float(cpus), "mem_mib": mib, "minutes": max(0.1, timeout / 60), "kind": hub_kind(command),
        "priority": priority, "pid": os.getpid(), "cwd": os.getcwd(),
        "command": described["command"][:60], "owner": described["owner"]}
    suite = queue_admit.suite(command, REPO)
    if suite:
        redirect = suite.allow_redirect and lane != "light"
        body = {**req, "kind": suite.kind, "cwd": str(suite.cwd), "args": suite.args,
                "purpose": {"normal": "check", "low": "measure", "publish": "merge"}[priority],
                "light": lane == "light", "timeout_s": timeout, "allow_redirect": redirect, "reuse": suite.allow_redirect,
                "in_slot": not redirect}  # older hubs only understand this redirect veto
        if os.environ.get("TZ"):
            body["tz"] = os.environ["TZ"]
        admission = hub_call("/api/admit", body, timeout=queue_admit.ADMIT_TIMEOUT_S) or {}
        run = admission.get("redirect")
        if redirect and isinstance(run, str) and re.fullmatch(r"run_\d+", run):
            print(f"Following test hub run {run}", flush=True)
            try:
                code = queue_admit.follow(hub_url(), run, timeout + max(0, deadline - time.monotonic()))
            except KeyboardInterrupt:
                return 130
            if code is not None:
                return code
        answer = queue_admit.slot(admission)
        if answer:
            code = run_in_slot(command, timeout, priority, lane, deadline, cpus, mib, answer, admission,
                               bool(suite.kind == "pytest" and suite.allow_redirect))
            if code is not None:
                return code
    answer = hub_call("/api/slots/request", req)
    if not answer or not isinstance(answer.get("id"), str):
        return None
    return run_in_slot(command, timeout, priority, lane, deadline, cpus, mib, answer, {}, False)


def run_in_slot(command: list[str], timeout: float, priority: str, lane: str, deadline: float,
                cpus: int, mib: int, answer: dict, admission: dict, reuse: bool) -> int | None:
    lease = answer["id"]
    code, beating = 1, Event()
    with testhub.live_entry(command) as entry:
        job = {"job": entry.stem, "lane": lane, "priority": priority, "lease": lease}
        if admission:
            job["admit"] = "wait" if admission.get("wait") else "now"
        testhub.log("enqueue", **job, via="hub", need_cpus=cpus, need_mib=mib, **testhub.describe(command))
        queued_at = time.monotonic()
        started_at = None
        peak = testhub.PeakWatch(entry)
        try:
            silent_since = last_reason = None
            while answer.get("state") == "waiting":
                if time.monotonic() >= deadline:
                    raise TimeoutError("Timed out waiting for the machine test hub")
                testhub.update(entry, status="queued")
                reason = str(answer.get("reason") or "")
                bottleneck = reason.partition(":")[0]
                if admission and reason and bottleneck != last_reason:
                    last_reason = bottleneck
                    print(f"Waiting for the test hub: {reason}", flush=True)
                time.sleep(HUB_POLL_S)
                got = hub_call(f"/api/slots/{lease}/heartbeat", {},
                               timeout=queue_admit.ADMIT_TIMEOUT_S if admission else HUB_TIMEOUT_S)
                if got is None:
                    if admission:
                        return None
                    silent_since = silent_since or time.monotonic()
                    if time.monotonic() - silent_since > HUB_SILENT_S:
                        print("The machine test hub stopped answering: taking the queue's lock", file=sys.stderr, flush=True)
                        return None
                    continue
                silent_since, answer = None, got
            if answer.get("state") != "granted":
                print(f"The machine test hub ended the request ({answer.get('state')}): returning to the queue",
                      file=sys.stderr, flush=True)
                return None
            started_at = time.monotonic()
            testhub.log("start", **job, wait_s=round(started_at - queued_at, 1))

            def beat() -> None:
                while not beating.wait(HUB_BEAT_S):
                    hub_call(f"/api/slots/{lease}/heartbeat", {})

            Thread(target=beat, daemon=True).start()
            Thread(target=screen_guard, args=(beating, job), daemon=True).start()
            env = queued_env(command, timeout)
            for name in answer.get("unset") or []:
                if str(name).startswith(HUB_ENV_PREFIXES):
                    env.pop(str(name), None)
            env.update({str(k): str(v) for k, v in (answer.get("env") or {}).items() if str(k).startswith(HUB_ENV_PREFIXES)})
            # The memory check inside the scope: this job's need and the
            # screen's 2 GiB, not the heavy lane's 10 GiB (the hub admitted it).
            floor = mib + SCREEN_MIB
            slot_marker = (answer.get("env") or {}).get("VERIFY_HUB_SLOT") if admission else None
            env.update(VERIFY_HUB_SLOT=str(slot_marker or os.getpid()), VERIFY_HUB_ENTRY=str(entry),
                       VERIFY_ADMIT_DEADLINE=str(deadline), VERIFY_SCOPE_NAME=scope_name(),
                       VERIFY_LANE_RUN="slot", VERIFY_FLOOR_MIB=str(floor),
                       VERIFY_SLOT_CPUS=str(cpus), VERIFY_SLOT_MIB=str(mib))
            if not prepare_scopes():
                return code
            testhub.update(entry, status="starting")
            with queue_admit.reuse_command(command, env, admission, reuse) as (argv, results):
                launch = scoped_command([shutil.which(argv[0]) or argv[0], *argv[1:]], timeout, "slot",
                                        ResourceLimits(cpus, mib, 0, setting("TASKS", 1024)))
                with open(os.devnull, "rb") as nothing, peak:
                    code = guarded_run(nothing.fileno(), entry, env, launch, timeout)
                code = queue_admit.reuse_exit(code, results)
            return code
        except TimeoutError as error:
            print(error, file=sys.stderr)
            code = 124
            return code
        except KeyboardInterrupt:
            code = 130
            return code
        finally:
            beating.set()
            hub_call(f"/api/slots/{lease}/release", {"exit": code if started_at else None,
                                                     "reason": "done" if started_at else "not started"})
            if started_at is not None or code in (124, 130):
                ended = time.monotonic()
                testhub.log("end", **job, exit=code, wait_s=round((started_at or ended) - queued_at, 1),
                            run_s=round(ended - started_at, 1) if started_at else None, peak_bytes=peak.peak)
            else:
                testhub.log("end", **job, exit=None, handed_to="queue" if admission else "lock")


# How far up the process tree a nested queue call looks for its queued job.
ANCESTRY_MAX_DEPTH = 64


def queued_parent() -> bool:
    """Check the inherited queue marker, recovering it from a live Linux
    slot guardian if a wrapper started the command with a clean environment."""
    slot = os.environ.get("VERIFY_HUB_SLOT", "")
    if sys.platform != "linux" or (slot and not slot.isdigit()):
        return bool(slot)
    try:
        # A clean environment loses the marker but keeps the kernel scope.
        # Outside our queue, never inspect other processes' environments.
        group = current_cgroup().name if not slot else ""
        if not slot and not group.startswith(scope_prefix() + "-"):
            return False
        pid, wanted = os.getppid(), int(slot) if slot else None
        for _ in range(ANCESTRY_MAX_DEPTH):
            if pid == wanted:
                return bool(process_started(pid))
            if pid <= 1:
                return False
            proc = Path("/proc") / str(pid)
            parent = int((proc / "stat").read_bytes().rsplit(b")", 1)[1].split()[1])
            if not slot:
                args = (proc / "cmdline").read_bytes().split(b"\0", 3)
                # Only guarded_run's direct child holds the original grant.
                if (len(args) == 4 and args[1] == os.fsencode(REPO / "scripts/docker_slot.py")
                        and args[2].isdigit()):
                    started = process_started(parent)
                    if not started or group != scope_name(parent, started):
                        return False
                    fields = (proc / "environ").read_bytes().split(b"\0")
                    marker = next((v.split(b"=", 1)[1] for v in fields if v.startswith(b"VERIFY_HUB_SLOT=")), b"")
                    if not marker or (marker.isdigit() and int(marker) != parent):
                        return False
                    os.environ["VERIFY_HUB_SLOT"] = os.fsdecode(marker)
                    return True
            pid = parent
    except (OSError, IndexError, ValueError):
        return False
    return False


def nested_command(command: list[str], timeout: float) -> int:
    """A job queued from inside a queued job runs at once, in the parent's
    slot and scope: queuing again would wait for what the parent holds."""
    print("Inside a queued job: running in its slot", flush=True)
    testhub.log("nested", parent=os.environ.get("VERIFY_HUB_SLOT", ""), **testhub.describe(command))
    # Only this wrapper owns the write end. Its death wakes the supervisor,
    # even when an outer timeout kills the wrapper before it can run finally.
    reader, writer = os.pipe()
    try:
        token = reader
        options: dict[str, Any] = {"start_new_session": True, "pass_fds": (reader,)}
        if sys.platform == "win32":
            import msvcrt
            token = msvcrt.get_osfhandle(reader)
            os.set_inheritable(reader, True)
            startup = subprocess.STARTUPINFO(lpAttributeList={"handle_list": [token]})
            options = {"startupinfo": startup, "creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
        launch = [sys.executable, str(REPO / "scripts/docker_slot.py"), "--nested", str(token), str(timeout),
                  shutil.which(command[0]) or command[0], *command[1:]]
        supervisor = subprocess.Popen(launch, env=queued_env(command, timeout), **options)
    except BaseException:
        os.close(writer)
        raise
    finally:
        os.close(reader)
    try:
        return supervisor.wait()
    except KeyboardInterrupt:
        return 130
    finally:
        os.close(writer)
        supervisor.wait()


def queue_command(command: list[str], timeout: float = QUEUE_TIMEOUT_S, priority: str = "normal",
                  lane: str = "heavy") -> int:
    if queued_parent():
        return nested_command(command, timeout)
    print("Waiting for the machine test queue", flush=True)
    deadline = time.monotonic() + setting("WAIT_SECONDS", 2700)
    scoped = local_linux()
    # On Linux every waiter leaves a ticket, and the order and the memory
    # wait are decided before the lock (queue_turn). Elsewhere the lock alone.
    # The memory floor applies where it always did: the local machine's
    # scoped runs; a CI runner has no floor (-1 always fits).
    if priority not in PRIORITIES:
        raise ValueError(f"priority must be one of {', '.join(PRIORITIES)}")
    if lane not in LANES:
        raise ValueError(f"lane must be one of {', '.join(LANES)}")
    if lane == "light" and timeout > LIGHT_MAX_S:
        raise ValueError(f"a light job runs at most {LIGHT_MAX_S} s; this one asks for {timeout:g} s")
    # The light lane is the local machine's: elsewhere its jobs take the
    # heavy lock (one job at a time, as before).
    lane = lane if scoped else "heavy"
    if scoped and os.environ.get("VERIFY_HUB") != "0" and (off := slots_off(lift=True)):
        print(f"{off}: one heavy job at a time", flush=True)
    elif scoped and os.environ.get("VERIFY_HUB") != "0":
        testhub.sweep()
        code = hub_command(command, timeout, priority, lane, deadline)
        if code is not None:
            return code if code >= 0 else 128 - code
    floor = (LIGHT_FLOOR_MIB if lane == "light" else setting("MIN_AVAILABLE_MIB", MIN_AVAILABLE_MIB)) if scoped else -1
    ticket = write_ticket(priority, floor, lane) if sys.platform == "linux" else None
    testhub.sweep()
    code = 1
    with testhub.live_entry(command) as entry:
        job = {"job": entry.stem, "lane": lane, "priority": priority}
        testhub.log("enqueue", **job, **testhub.describe(command))
        queued_at = time.monotonic()
        started_at = None
        peak = testhub.PeakWatch(entry)
        try:
            with (queue_turn(ticket, deadline, entry, lane) if ticket else machine_queue(lane_lock(lane), deadline)) as lock:
                started_at = time.monotonic()
                testhub.log("start", **job, wait_s=round(started_at - queued_at, 1))
                executable = shutil.which(command[0]) or command[0]
                launch = [executable, *command[1:]]
                env = queued_env(command, timeout)
                env["VERIFY_HUB_SLOT"] = str(os.getpid())
                if scoped:
                    if not prepare_scopes():
                        return code
                    wait_for_memory(deadline, entry, floor)
                    env["VERIFY_HUB_ENTRY"] = str(entry)
                    env["VERIFY_ADMIT_DEADLINE"] = str(deadline)
                    env["VERIFY_SCOPE_NAME"] = scope_name()
                    env["VERIFY_LANE_RUN"] = lane
                    env["VERIFY_FLOOR_MIB"] = str(floor)
                    launch = scoped_command(launch, timeout, lane)
                testhub.update(entry, status="starting" if scoped else "running")
                if scoped:
                    with peak:
                        code = guarded_run(lock, entry, env, launch, timeout)
                    return code
                child = subprocess.Popen(launch, env=env, start_new_session=not WINDOWS,
                                         creationflags=cast(Any, subprocess).CREATE_NEW_PROCESS_GROUP if WINDOWS else 0)
                try:
                    code = child.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    print(f"Queued command timed out after {timeout:g}s.", file=sys.stderr, flush=True)
                    stop_process(child)
                    code = 124
                    return code
                except KeyboardInterrupt:
                    stop_process(child)
                    raise
        except TimeoutError as error:
            print(error, file=sys.stderr)
            code = 124
            return code
        except KeyboardInterrupt:
            code = 130
            return code
        finally:
            if ticket is not None:
                ticket.path.unlink(missing_ok=True)
            ended = time.monotonic()
            testhub.log("end", **job, exit=code, wait_s=round((started_at or ended) - queued_at, 1),
                        run_s=round(ended - started_at, 1) if started_at else None, peak_bytes=peak.peak)
    return code if code >= 0 else 128 - code


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, epilog="To queue another command, use %(prog)s queue [--timeout SECONDS] -- COMMAND [ARG ...].",
    )
    if sys.argv[1:2] == ["_scope_exec"]:
        scope_exec(sys.argv[2], sys.argv[3:])
    if sys.argv[1:2] == ["_profile"] and os.environ.get("VERIFY_HUB_SLOT"):
        _, _, sha, directory, profile, jobs, queued_at = sys.argv
        return verify(sha, Path(directory), profile, int(jobs), float(queued_at))
    if sys.argv[1:2] == ["hub-on"]:
        # Undo the screen guard: jobs take the hub's slots again.
        hub_off_mark().unlink(missing_ok=True)
        testhub.log("hub-on")
        print("The test hub's slots are on again")
        return 0
    if sys.argv[1:2] == ["status"]:
        print(slots_off() or "Slots on")
        return 0
    if sys.argv[1:2] == ["queue"]:
        queue_parser = argparse.ArgumentParser(prog=f"{parser.prog} queue")
        queue_parser.add_argument("--timeout", type=queue_timeout, default=setting("TIMEOUT_SECONDS", QUEUE_TIMEOUT_S),
                                  help="per-run deadline in seconds after acquiring the lock (default: 2700)")
        queue_parser.add_argument("--lane", default=os.environ.get("VERIFY_LANE", "heavy"),
                                  help=f"light: beside the heavy job, at most {LIGHT_LIMITS_CPUS} CPUs, "
                                       f"{LIGHT_LIMITS_MIB} MiB and {LIGHT_MAX_S} s (default: heavy)")
        queue_parser.add_argument("--priority", choices=list(PRIORITIES), default=os.environ.get("VERIFY_PRIORITY", "normal"),
                                  help="publish steps first, measurements (low) last; one class in arrival order")
        tail = sys.argv[2:]
        split = tail.index("--") if "--" in tail else len(tail)
        args = queue_parser.parse_args(tail[:split])
        if args.priority not in PRIORITIES:  # a default from VERIFY_PRIORITY is not checked by argparse
            queue_parser.error(f"VERIFY_PRIORITY must be one of {', '.join(PRIORITIES)}")
        if args.lane not in LANES:  # a default from VERIFY_LANE is not checked by argparse either
            queue_parser.error(f"--lane / VERIFY_LANE must be one of {', '.join(LANES)}")
        timeout = args.timeout
        if args.lane == "light":
            given = "--timeout" in tail[:split] or "VERIFY_TIMEOUT_SECONDS" in os.environ
            if not given:
                timeout = LIGHT_MAX_S
            elif timeout > LIGHT_MAX_S:
                queue_parser.error(f"a light job runs at most {LIGHT_MAX_S} s")
        if not tail[split + 1:]:
            queue_parser.error("queue requires -- followed by a command")
        return queue_command(tail[split + 1:], timeout, args.priority, args.lane)
    parser.add_argument("profile", choices=["fast", "waves"])
    parser.add_argument("--ref", default="HEAD", help="commit to snapshot before waiting for the queue")
    parser.add_argument("--jobs", type=int, choices=[1, 2], default=1, help="run one or two groups at once for the waves pilot")
    args = parser.parse_args()
    if args.profile == "fast" and args.jobs != 1:
        parser.error("--jobs is only available for waves")
    sha = git("rev-parse", "--verify", "--end-of-options", f"{args.ref}^{{commit}}")
    directory = Path(tempfile.mkdtemp(prefix=f"sp-verify-{sha[:8]}-"))
    queued_at = time.monotonic()
    write_report(directory, {"run_id": directory.name, "family": "test", "sha": sha, "profile": args.profile, "status": "queued"})
    print(f"{sha} · waiting for the machine test queue · {directory}", flush=True)
    return queue_command([sys.executable, str(Path(__file__).resolve()), "_profile", sha, str(directory),
                          args.profile, str(args.jobs), str(queued_at)], setting("TIMEOUT_SECONDS", QUEUE_TIMEOUT_S))


if __name__ == "__main__":
    raise SystemExit(main())
