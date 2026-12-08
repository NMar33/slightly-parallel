"""Supervise queue workloads when their owners exit or their deadlines expire."""
from collections.abc import Callable
import os
from pathlib import Path
import select
import subprocess
import sys
from threading import Event, Thread
import time


from verify import stop_process, stop_scope


GUARD_POLL_S = 0.1
CLEANUP_RETRY_S = 2
LABEL = "io.slightly-parallel.test-hub"
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000


def reap(receipt: Path) -> None:
    if not receipt.exists():
        return
    daemon = subprocess.check_output(["docker", "info", "--format", "{{.ID}}"], text=True).strip()
    if not daemon or receipt.read_text() != daemon:
        raise RuntimeError("Docker daemon differs from the one that owns the container")
    containers = subprocess.check_output(
        ["docker", "ps", "-aq", "--filter", f"label={LABEL}={receipt.stem}"], text=True,
    ).split()
    if containers:
        subprocess.run(["docker", "rm", "-f", *containers], check=True)
    receipt.unlink()


def windows_process_job() -> None:
    """Enrol this disposable supervisor before it can start a workload.
    Its non-inheritable job handle closes on process exit, killing every member.
    """
    if sys.platform != "win32":
        raise OSError("Job Objects require Windows")
    import ctypes
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):
        _fields_ = [("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
                    ("flags", wintypes.DWORD), ("min_ws", ctypes.c_size_t), ("max_ws", ctypes.c_size_t),
                    ("active_processes", wintypes.DWORD), ("affinity", ctypes.c_size_t),
                    ("priority", wintypes.DWORD), ("scheduling", wintypes.DWORD)]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [("basic", BasicLimits), ("io_counters", ctypes.c_uint64 * 6),
                    ("memory_limits_and_peaks", ctypes.c_size_t * 4)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    limits = ExtendedLimits()
    limits.basic.flags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not kernel.SetInformationJobObject(job, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                                          ctypes.byref(limits), ctypes.sizeof(limits)):
        raise ctypes.WinError(ctypes.get_last_error())
    current_process = wintypes.HANDLE(-1)
    if not kernel.AssignProcessToJobObject(job, current_process):
        raise ctypes.WinError(ctypes.get_last_error())


def owner_waiter(owner: int) -> Callable[[float], bool]:
    """EOF means the launcher closed its last copy, including on forced exit."""
    if sys.platform != "win32":
        return lambda delay: bool(select.select([owner], [], [], delay)[0])

    import msvcrt
    fd = msvcrt.open_osfhandle(owner, os.O_RDONLY)
    os.set_inheritable(fd, False)
    gone = Event()

    def watch_pipe() -> None:
        try:
            os.read(fd, 1)
        finally:
            os.close(fd)
            gone.set()

    Thread(target=watch_pipe, daemon=True).start()
    return gone.wait


def supervise(owner: int, timeout: float, launch: list[str]) -> int:
    if sys.platform == "win32":
        windows_process_job()
    wait_for_owner = owner_waiter(owner)
    deadline = time.monotonic() + timeout
    child = subprocess.Popen(launch, start_new_session=sys.platform != "win32")
    completed = False
    try:
        while child.poll() is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                print(f"Queued command timed out after {timeout:g}s.", file=sys.stderr, flush=True)
                return 124
            if wait_for_owner(min(GUARD_POLL_S, remaining)):
                return 130
        completed = True
        return child.returncode if child.returncode >= 0 else 128 - child.returncode
    finally:
        if sys.platform != "win32" and not completed:
            stop_process(child)
        # On Windows exiting this interpreter releases the kill-on-close job.


def guard(lock: int, owner: int, timeout: float, launch: list[str]) -> int:
    receipt = Path(os.environ["VERIFY_DOCKER_RECEIPT"])
    try:
        return supervise(owner, timeout, launch)
    finally:
        while True:
            try:
                stop_scope(os.environ["VERIFY_SCOPE_NAME"])
                reap(receipt)
                break
            except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                print(f"Holding the test slot for cleanup: {error}", file=sys.stderr, flush=True)
                time.sleep(CLEANUP_RETRY_S)
        os.close(lock)


if __name__ == "__main__":
    if sys.argv[1] == "--nested":
        sys.exit(supervise(int(sys.argv[2]), float(sys.argv[3]), sys.argv[4:]))
    sys.exit(guard(int(sys.argv[1]), int(sys.argv[2]), float(sys.argv[3]), sys.argv[4:]))
