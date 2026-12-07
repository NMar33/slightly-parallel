"""What the store series' driver gives its load and its faults: a test series
that runs the dashboard under an imitated day of use, through failures.

Server: one scratch server process (uvicorn, series_app:app) over a scratch
data root, on the same port every time it starts, so a client's address
stays valid across a kill and a restart.

Ctx: the fields series_faults.run_fault reads — data_root, start_server(),
stop_server(s, kill=False), hook(payload, kill_after), acked(), compare().
Never the operator's data root or port: everything is under the work folder.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))
from backend import chatstore  # noqa: E402

HOOK = ROOT / "scripts" / "hooks" / "claude-code-capture.py"

HEALTH_TIMEOUT_S = 120.0
HEALTH_PROBE_TIMEOUT_S = 2.0
HEALTH_POLL_S = 0.2
STOP_TIMEOUT_S = 15.0


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def scratch_env(work: Path, data: Path, port: int) -> dict[str, str]:
    """The environment of the scratch server and of the hooks writing to it."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("SP_")}
    env.update({
        "HOME": str(work / "home"), "USERPROFILE": str(work / "home"),
        "SP_DATA_ROOT": str(data), "SP_PORT": str(port), "SP_SANDBOX": "1",
        "SP_LOG_DIR": str(work / "logs"), "SP_EXAMPLES": "0", "SP_UI_DEV": "",
        "SP_CHAT_SIGNAL": "1", "SHELL": "/bin/sh",
    })
    return env


@dataclass
class Server:
    work: Path
    data: Path
    port: int
    proc: subprocess.Popen | None = None
    starts: int = 0
    #: Seconds from each start to the first healthy answer.
    health_s: list[float] = field(default_factory=list)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> Server:
        (self.work / "home").mkdir(parents=True, exist_ok=True)
        log = open(self.work / f"server-{self.starts}.log", "wb")  # noqa: SIM115 — the process owns it
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "--app-dir", str(ROOT / "scripts" / "perf"), "series_app:app",
             "--host", "127.0.0.1", "--port", str(self.port), "--log-level", "warning"],
            cwd=ROOT / "backend", env=scratch_env(self.work, self.data, self.port), stdout=log, stderr=log,
        )
        self.starts += 1
        self.health_s.append(round(self.wait_healthy(), 3))
        return self

    def wait_healthy(self, timeout_s: float = HEALTH_TIMEOUT_S) -> float:
        started = time.monotonic()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        while time.monotonic() - started < timeout_s:
            if self.proc is not None and self.proc.poll() is not None:
                raise RuntimeError(f"the scratch server exited with {self.proc.returncode}")
            try:
                with opener.open(self.url + "/api/health", timeout=HEALTH_PROBE_TIMEOUT_S) as answer:
                    if answer.status == 200:
                        return time.monotonic() - started
            except OSError:
                pass
            time.sleep(HEALTH_POLL_S)
        raise TimeoutError("the scratch server did not answer /api/health")

    def stop(self, kill: bool = False) -> None:
        if self.proc is None or self.proc.poll() is not None:
            return
        if kill:
            self.proc.kill()  # SIGKILL; TerminateProcess on Windows
        else:
            self.proc.terminate()
        try:
            self.proc.wait(STOP_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()


@dataclass
class Ctx:
    work: Path
    data_root: Path
    server: Server
    project: str = "series"
    events: list[dict[str, Any]] = field(default_factory=list)
    acked_turns: list[dict[str, Any]] = field(default_factory=list)
    compares: int = 0
    #: Writes a fault acknowledged (ack()); the load's go into acked_turns.
    acked_writes: list[dict[str, Any]] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def log(self, event: dict[str, Any]) -> None:
        with self._lock:
            self.events.append({"t": round(time.time(), 3), **event})

    def start_server(self) -> Server:
        return self.server.start()

    def stop_server(self, s: Server | None = None, kill: bool = False) -> None:
        (s or self.server).stop(kill=kill)

    def hook(self, payload: dict[str, Any], kill_after: float | None = None, project: str | None = None) -> bool:
        """The real Claude Code capture hook, given this payload on stdin."""
        proc = subprocess.Popen(
            [sys.executable, str(HOOK), "--project", project or self.project, "--data-root", str(self.data_root)],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env=scratch_env(self.work, self.data_root, self.server.port),
        )
        assert proc.stdin is not None
        try:
            proc.stdin.write(json.dumps(payload).encode("utf-8"))
            proc.stdin.close()
        except OSError:
            pass
        try:
            return proc.wait(kill_after) == 0 if kill_after is not None else proc.wait() == 0
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            return False

    def ack(self, kind: str, ident: str, **detail: Any) -> None:
        """A write the server acknowledged: a task, a note, a message."""
        with self._lock:
            self.acked_writes.append({"kind": kind, "id": ident, **detail})

    def writes(self) -> list[dict[str, Any]]:
        """Every acknowledged write so far, turns included."""
        with self._lock:
            return [*self.acked_turns, *self.acked_writes]

    def visible(self, spared: set[tuple] | frozenset[tuple] = frozenset(), label: str = "") -> dict[str, Any]:
        """Each acknowledged write, asked for by itself, in the live server
        and in a cold build: the ones missing, but for those a fault cut on
        purpose (spared: (folder, sha) for turns, (kind, id) for the rest)."""
        import series_compare

        def kept(w: dict[str, Any]) -> bool:
            if (w.get("kind") or "turn") == "turn":
                folder = w.get("folder") or str(chatstore.folder(self.data_root, w["project"], w["agent"]))
                return (folder, w.get("sha", "")) not in spared
            return (w["kind"], w["id"]) not in spared

        writes = [w for w in self.writes() if kept(w)]
        path = self.work / f"acked-{label or 'now'}.json"
        path.write_text(json.dumps(writes, default=str), encoding="utf-8")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        url = f"{self.server.url}/series/visible?file={urllib.parse.quote(str(path))}"
        with opener.open(url, timeout=series_compare.READOUT_TIMEOUT_S) as answer:
            live = json.load(answer)["missing"]
        from backend.db import ViewStore

        cold_store = ViewStore(self.data_root)
        cold_store.rebuild()
        cold = series_compare.missing_writes(cold_store, self.data_root, writes)
        return {"writes": len(writes), "missing_live": live, "missing_cold": cold, "ok": not live and not cold}

    def acked(self) -> list[tuple[str, str, str]]:
        """(chat folder, sha256 of the prompt, marker) of every acknowledged turn so far."""
        with self._lock:
            turns = list(self.acked_turns)
        out = []
        for t in turns:
            if t.get("kind"):
                continue  # the load's message and note rows share the list (writes() reads them)
            folder = t.get("folder") or str(chatstore.folder(self.data_root, t["project"], t["agent"]))
            out.append((folder, t.get("sha", ""), t.get("marker", "")))
        return out

    def compare(self, label: str = "") -> dict[str, Any]:
        """The invariant now; a mismatch keeps both sides under work/mismatch/<n>[-label]."""
        import series_compare

        self.compares += 1
        name = f"{self.compares:03d}" + (f"-{label}" if label else "")
        return series_compare.compare(self.server.url, self.data_root, self.work / "mismatch" / name)
