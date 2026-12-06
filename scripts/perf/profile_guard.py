"""Run one Linux profile sample with a private directory and a bounded process tree."""

import contextlib
import ctypes
import json
import math
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import psutil

MIB = 2**20
DISK_LIMIT = 6 * 1024 * MIB
MEMORY_LIMIT = 6 * 1024 * MIB
DISK_RESERVE = 512 * MIB
POLL_INTERVAL_S = 0.5
DISK_INTERVAL_S = 2
EXIT_TIMEOUT_S = 2
GUARD_GRACE_S = 15
PROCESS_LIMIT = 384
SCRATCH_ENTRY_LIMIT = 100_000
RESULT_LIMIT_BYTES = 32 * MIB
ERROR_LIMIT_CHARS = 1000
PR_SET_PDEATHSIG = 1
PR_SET_CHILD_SUBREAPER = 36


def disk_used(root):
    # Count sparse files by logical length. Do not follow scratch symlinks.
    total = entries = 0
    for parent, directories, names in os.walk(root):
        entries += len(directories) + len(names)
        if entries > SCRATCH_ENTRY_LIMIT:
            raise RuntimeError("sample exceeded its scratch entry budget")
        for name in names:
            with contextlib.suppress(FileNotFoundError):
                total += (Path(parent) / name).lstat().st_size
    return total


def _prctl(setting, value):
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(setting, value, 0, 0, 0):
        raise OSError(ctypes.get_errno(), "cannot configure profile process supervisor")


def _children(parent):
    with contextlib.suppress(psutil.NoSuchProcess):
        return parent.children(recursive=True)
    return []


def _stop_children(parent):
    for sig in (signal.SIGTERM, signal.SIGKILL):
        deadline = time.monotonic() + EXIT_TIMEOUT_S
        while children := _children(parent):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            for child in reversed(children):
                with contextlib.suppress(psutil.NoSuchProcess):
                    child.send_signal(sig)
            psutil.wait_procs(children, timeout=remaining)
    if _children(parent):
        raise RuntimeError("private sample left processes after cleanup")


def _hub_slot():
    slot = os.environ.get("VERIFY_HUB_SLOT", "")
    if not slot.isdecimal() or int(slot) <= 0:
        return False
    if os.environ.get("GITHUB_ACTIONS") == "true":
        # Hosted runners use the queue without the local systemd scope.
        for parent in psutil.Process().parents():
            if parent.pid == int(slot):
                with contextlib.suppress(psutil.NoSuchProcess):
                    argv = parent.cmdline()
                    return any(Path(path).name == "verify.py" and next_arg == "queue"
                               for path, next_arg in zip(argv, argv[1:]))
                break
        return False
    scope = os.environ.get("VERIFY_SCOPE_NAME", "")
    if not re.fullmatch(r"sp-test-hub-[0-9a-f]{16}\.scope", scope):
        return False
    return any(
        line.startswith("0::") and scope in line.split("/")
        for line in Path("/proc/self/cgroup").read_text(encoding="utf-8").splitlines()
    )


def _full_mode(args):
    return "--mode=full" in args or any(
        flag == "--mode" and value == "full" for flag, value in zip(args, args[1:])
    )


def _validate_limits(args, timeout_s, disk_limit, memory_limit, process_limit):
    if sys.platform != "linux":
        raise RuntimeError("the profile process supervisor requires Linux")
    if _full_mode(args) and not _hub_slot():
        raise RuntimeError("full profile samples require a verified test hub slot")
    if any(arg == "--scratch" or arg.startswith("--scratch=") for arg in args):
        raise ValueError("the profile supervisor owns the scratch directory")
    if type(timeout_s) not in (int, float) or not math.isfinite(timeout_s) or timeout_s <= 0:
        raise ValueError("the sample timeout must be finite and positive")
    for value, ceiling in ((disk_limit, DISK_LIMIT), (memory_limit, MEMORY_LIMIT), (process_limit, PROCESS_LIMIT)):
        if type(value) is not int or not 0 < value <= ceiling:
            raise ValueError("sample resource limits must be positive integers within the profile limits")


def _read_result(root):
    path = root / "result.json"
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise RuntimeError("sample result is missing or is not a private file") from exc
    with os.fdopen(descriptor, encoding="utf-8") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > RESULT_LIMIT_BYTES:
            raise RuntimeError("sample result exceeds its bounded JSON file format")
        result = json.load(stream)
    if not isinstance(result, dict):
        raise RuntimeError("sample result is not a JSON object")
    return result


def _measure(parent, memory_limit, process_limit):
    children = _children(parent)
    if len(children) > process_limit:
        raise RuntimeError("sample exceeded its process budget")
    rss = 0
    for child in children:
        with contextlib.suppress(psutil.NoSuchProcess):
            rss += child.memory_info().rss
    if rss > memory_limit:
        raise RuntimeError("sample exceeded its memory budget")
    return rss


def _measure_disk(root, disk_limit):
    used = disk_used(root)
    if used > disk_limit or shutil.disk_usage(root).free < DISK_RESERVE:
        raise RuntimeError("sample exceeded its disk budget")
    return used


def _run_worker(program, args, root, *, timeout_s, disk_limit, memory_limit, process_limit, interrupted):
    parent = psutil.Process()
    folder = str(root)
    env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": folder, "TMPDIR": folder, "LANG": "C.UTF-8",
           "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1"}
    began = time.monotonic()
    deadline = began + timeout_s
    if interrupted():
        raise InterruptedError("profile supervisor interrupted")
    with (root / "worker.log").open("wb") as log:
        worker = subprocess.Popen([sys.executable, str(program), *args, "--scratch", folder],
                                  env=env, cwd=root, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                  start_new_session=True)
        peak_memory = peak_disk = 0
        next_disk = began
        try:
            while True:
                now = time.monotonic()
                if interrupted():
                    raise InterruptedError("profile supervisor interrupted")
                if now >= deadline:
                    raise TimeoutError("sample exceeded its time budget")
                peak_memory = max(peak_memory, _measure(parent, memory_limit, process_limit))
                if now >= next_disk:
                    peak_disk = max(peak_disk, _measure_disk(root, disk_limit))
                    next_disk = now + DISK_INTERVAL_S
                if worker.poll() is not None:
                    break
                try:
                    worker.wait(timeout=min(POLL_INTERVAL_S, max(0, deadline - time.monotonic())))
                except subprocess.TimeoutExpired:
                    pass
        finally:
            _stop_children(parent)
            worker.poll()
    peak_disk = max(peak_disk, _measure_disk(root, disk_limit))
    result = _read_result(root)
    if worker.returncode or "error" in result:
        raise RuntimeError(result.get("error", f"sample failed (exit {worker.returncode})"))
    result["resources"] = {"tree_rss_peak_bytes": peak_memory, "scratch_peak_bytes": peak_disk,
                           "elapsed_s": time.monotonic() - began}
    return result


def _supervise(expected_parent):
    cancelled = False

    def stop(_signal, _frame):
        nonlocal cancelled
        cancelled = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    _prctl(PR_SET_PDEATHSIG, signal.SIGTERM)
    if os.getppid() != expected_parent or cancelled:
        raise InterruptedError("profile supervisor lost its caller")
    _prctl(PR_SET_CHILD_SUBREAPER, 1)
    options = json.load(sys.stdin)
    args = options["args"]
    _validate_limits(args, options["timeout_s"], options["disk_limit"], options["memory_limit"], options["process_limit"])
    if shutil.disk_usage("/tmp").free < options["disk_limit"] + DISK_RESERVE:
        raise RuntimeError("insufficient free scratch space for the disk budget")
    with tempfile.TemporaryDirectory(prefix="sp-profile-", dir="/tmp") as folder:
        return _run_worker(root=Path(folder), **options, interrupted=lambda: cancelled)


def _stop_supervisor(supervisor):
    if supervisor.poll() is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        supervisor.terminate()
    try:
        supervisor.communicate(timeout=GUARD_GRACE_S)
    except subprocess.TimeoutExpired:
        # The supervisor normally drains all setsid children itself. Reserve
        # a direct fallback for a stalled supervisor during caller teardown.
        try:
            with contextlib.suppress(psutil.NoSuchProcess):
                _stop_children(psutil.Process(supervisor.pid))
        finally:
            supervisor.kill()
            supervisor.communicate(timeout=EXIT_TIMEOUT_S)


def run_sample(program, args, *, timeout_s, disk_limit=DISK_LIMIT, memory_limit=MEMORY_LIMIT,
               process_limit=PROCESS_LIMIT):
    """Launch the private subreaper without taking ownership of the caller's children."""
    arguments = list(args)
    _validate_limits(arguments, timeout_s, disk_limit, memory_limit, process_limit)
    options = {"program": str(Path(program).resolve(strict=True)), "args": arguments,
               "timeout_s": timeout_s, "disk_limit": disk_limit, "memory_limit": memory_limit,
               "process_limit": process_limit}
    with subprocess.Popen(
        [sys.executable, "-I", str(Path(__file__).resolve()), str(os.getpid())],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, start_new_session=True,
    ) as supervisor:
        try:
            raw, _ = supervisor.communicate(input=json.dumps(options), timeout=timeout_s + GUARD_GRACE_S)
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError("profile supervisor exceeded its time budget") from exc
        finally:
            _stop_supervisor(supervisor)
    if supervisor.returncode or not raw:
        raise RuntimeError(f"profile supervisor exited without a report (exit {supervisor.returncode})")
    result = json.loads(raw)
    if "failure" in result:
        error = TimeoutError if result["failure"] == "TimeoutError" else RuntimeError
        raise error(result["reason"])
    return result["sample"]


def _main():
    try:
        sample = _supervise(int(sys.argv[1]))
        output = json.dumps({"sample": sample}, allow_nan=False)
    except (OSError, RuntimeError, ValueError) as exc:
        output = json.dumps({"failure": type(exc).__name__, "reason": str(exc)[:ERROR_LIMIT_CHARS]})
    with contextlib.suppress(BrokenPipeError):
        print(output, flush=True)


if __name__ == "__main__":
    _main()
