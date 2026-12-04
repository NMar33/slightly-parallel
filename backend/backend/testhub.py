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


def directory() -> Path:
    return Path.home() / ".slightly-parallel" / "test-hub"


def update(path: Path, **fields) -> None:
    row = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    row.update(fields)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(row), encoding="utf-8")
    tmp.replace(path)


@contextmanager
def live_entry(command):
    root = directory()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = root / (uuid.uuid4().hex + ".json")
    # Show the runner and suite, excluding arbitrary command arguments or secrets.
    name = Path(command[0]).name
    if command[1:3] == ["-m", "pytest"]:
        name = "pytest"
    elif len(command) > 1 and Path(command[1]).name == "verify.py" and "_profile" in command:
        name = "verify " + command[5]
    elif name in {"npm", "npm.cmd", "npx"}:
        name = " ".join([name, *(v for v in command[1:4] if v in {"test", "run", "e2e", "build", "vitest", "playwright"})])
    owner = next((os.environ[k] for k in ("VERIFY_OWNER", "SP_AGENT_ID", "SP_TERMINAL", "CODEX_THREAD_ID")
                  if os.environ.get(k)), getpass.getuser())
    try:
        update(path, pid=os.getpid(), submitted=time.time(), owner=owner[:120], command=name,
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
