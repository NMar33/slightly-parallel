"""Live, per-user test queue entries shared by the CLI and Monitor."""
from __future__ import annotations

from contextlib import contextmanager
import getpass
import json
import os
from pathlib import Path
import sys
import time
import uuid

from .hookshared import replace_file


def directory() -> Path:
    return Path.home() / ".slightly-parallel" / "test-hub"


def update(path: Path, **fields) -> None:
    row = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    row.update(fields)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(row), encoding="utf-8")
    replace_file(tmp, path)


LOG_NAME = "log.jsonl"


def log_path() -> Path:
    return directory() / LOG_NAME


def log(event: str, **fields) -> None:
    """One line per job event (enqueue, start, end, abandoned), appended:
    the queue's history, so waits and runs can be measured afterwards. A
    failure to log never stops a job."""
    try:
        directory().mkdir(mode=0o700, parents=True, exist_ok=True)
        with log_path().open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": round(time.time(), 3), "event": event, **fields}) + "\n")
    except OSError:
        pass


def describe(command) -> dict:
    """The job's runner and suite as the hub shows them, and its owner; no
    arbitrary command arguments (they may hold secrets)."""
    name = Path(command[0]).name
    if command[1:3] == ["-m", "pytest"]:
        name = "pytest"
    elif len(command) > 1 and Path(command[1]).name == "verify.py" and "_profile" in command:
        name = "verify " + command[5]
    elif name in {"npm", "npm.cmd", "npx"}:
        name = " ".join([name, *(v for v in command[1:4] if v in {"test", "run", "e2e", "build", "vitest", "playwright"})])
    owner = next((os.environ[k] for k in ("VERIFY_OWNER", "SP_AGENT_ID", "SP_TERMINAL", "CODEX_THREAD_ID")
                  if os.environ.get(k)), getpass.getuser())
    return {"command": name, "owner": owner[:120]}


def _started_at(pid: int) -> float | None:
    """When a process started (epoch seconds), None when it is gone. From
    /proc on Linux (verify.py runs on a Python without psutil there), from
    psutil elsewhere."""
    if sys.platform == "linux":
        try:
            fields = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()
            if fields[0] in ("Z", "X"):
                return None
            boot = next(float(line.split()[1]) for line in Path("/proc/stat").read_text(encoding="utf-8").splitlines()
                        if line.startswith("btime "))
            return boot + int(fields[19]) / os.sysconf("SC_CLK_TCK")
        except (OSError, IndexError, ValueError, StopIteration):
            return None
    import psutil
    try:
        return psutil.Process(pid).create_time()
    except psutil.Error:
        return None


def _alive(row: dict) -> bool:
    """The entry's waiter still runs: its pid is there and started before
    the entry was written (a later process with the same pid is not it)."""
    try:
        started = _started_at(int(row["pid"]))
        return started is not None and started <= float(row["submitted"]) + 1
    except (KeyError, TypeError, ValueError):
        return False


def sweep() -> int:
    """Remove the entries of waiters that died (a closed shell, a killed
    agent) and log each as abandoned; the number removed."""
    removed = 0
    for path in directory().glob("*.json"):
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if _alive(row):
            continue
        log("abandoned", job=path.stem, status=row.get("status"), command=row.get("command"),
            owner=row.get("owner"), submitted=row.get("submitted"),
            waited_s=round(time.time() - float(row.get("submitted") or time.time()), 1))
        path.unlink(missing_ok=True)
        removed += 1
    return removed


def scope_peak(path: Path) -> int | None:
    """memory.peak of the scope a running job's workload is in, or None."""
    try:
        row = json.loads(path.read_text(encoding="utf-8"))
        pid, unit = row.get("workload_pid"), row.get("unit")
        if not pid or not unit or sys.platform != "linux":
            return None
        group = Path(f"/proc/{pid}/cgroup").read_text(encoding="utf-8").split("0::")[1].strip()
        if Path(group).name != unit:
            return None
        return int((Path("/sys/fs/cgroup") / group.lstrip("/") / "memory.peak").read_text(encoding="utf-8"))
    except (OSError, IndexError, ValueError, TypeError):
        return None


class PeakWatch:
    """While a scoped job runs, keep the largest memory.peak its scope
    reports (read every few seconds: the scope is gone by the time the job
    has ended)."""

    def __init__(self, entry: Path, every: float = 2.0) -> None:
        import threading
        self.entry, self.every, self.peak = entry, every, None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="sp-test-memory", daemon=True)

    def _run(self) -> None:
        while not self._stop.wait(self.every):
            value = scope_peak(self.entry)
            if value is not None:
                self.peak = max(self.peak or 0, value)

    def __enter__(self) -> "PeakWatch":
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._stop.set()
        self._thread.join(timeout=self.every + 1)


@contextmanager
def live_entry(command):
    root = directory()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = root / (uuid.uuid4().hex + ".json")
    # Show the runner and suite, excluding arbitrary command arguments or secrets.
    try:
        update(path, pid=os.getpid(), submitted=time.time(), **describe(command),
               status="queued", peak_bytes=None)
        yield path
    finally:
        path.unlink(missing_ok=True)


def snapshot() -> list[dict]:
    import psutil
    rows = []
    for path in directory().glob("*.json"):
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
            if psutil.Process(row["pid"]).create_time() > row["submitted"] + 1:
                continue
            pid = row.get("workload_pid")
            if pid and sys.platform == "linux":
                try:
                    group = Path(f"/proc/{pid}/cgroup").read_text(encoding="utf-8").split("0::")[1].strip()
                    if Path(group).name == row["unit"]:
                        row["peak_bytes"] = int((Path("/sys/fs/cgroup") / group.lstrip("/") / "memory.peak").read_text(encoding="utf-8"))
                except (OSError, IndexError, ValueError):
                    pass
            rows.append({key: row.get(key) for key in ("owner", "command", "status", "submitted", "peak_bytes")})
        except (psutil.Error, OSError, ValueError, KeyError, TypeError):
            continue
    return sorted(rows, key=lambda row: row["submitted"])
