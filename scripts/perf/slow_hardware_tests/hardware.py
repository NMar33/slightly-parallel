"""An isolated Linux load on the installed hook and the loopback API."""

from __future__ import annotations

import json
import math
import os
import re
import resource
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "scripts" / "perf"))

from series_ctx import scratch_env

from backend import chatstore

SAMPLES = 120
PROBES = 5
# Raw paired hook CPU p95/p99 was 146/151 ms for Prompt and 149/164 ms
# for Stop. Allow for variation and syscall accounting in the I/O probe.
CPU_P95_MS, CPU_P99_MS = 225, 275
# The two warmups pre-create the project. The measured direct Prompt and
# Stop should spend at most one extra fsync above their observed 6 and 7.
FSYNC_MAX = {"prompt": 7, "stop": 8}
ANSWER_BYTES = 128 * 1024
START_TIMEOUT_S = 40
HTTP_TIMEOUT_S = 10
COMPILER_TIMEOUT_S = 20
CPU_SLICE_S = 0.04
CHILD_EXIT_TIMEOUT_S = 10
CPU_CALIBRATION_TIMEOUT_S = 8
DISK_CALIBRATION_TIMEOUT_S = 10
SERVER_POLL_INTERVAL_S = 0.02
HOOK = ROOT / "scripts" / "hooks" / "claude-code-capture.py"
PROJECT = "SLOW"
IO_STATS = re.compile(rb"^slow-disk read=(\d+) write=(\d+) sync=(\d+)$", re.MULTILINE)


def percentiles(samples: list[float]) -> dict[str, float | int]:
    ordered = sorted(samples)
    return {"samples": len(ordered), **{
        f"p{p}": round(ordered[math.ceil(p / 100 * len(ordered)) - 1], 2)
        for p in (50, 95, 99)
    }}


class Limits:
    def __init__(self, work: Path, kind: str):
        self.work, self.kind = work, kind
        self.data = work / "data"
        self.data.mkdir()
        self.env = scratch_env(work, self.data, 0)
        # No inherited operator paths, injected loader, editor hooks, socket or proxy.
        for key in ("LD_PRELOAD", "LD_AUDIT", "PYTHONPATH", "PYTHONHOME", "TMUX", "HTTP_PROXY", "HTTPS_PROXY",
                    "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            self.env.pop(key, None)
        for name in ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "TMUX_TMPDIR"):
            path = work / name.lower()
            path.mkdir()
            self.env[name] = str(path)
        self.env.update(SP_FSYNC="1", SP_CHAT_SIGNAL="0", SP_BACKUP_ROOT=str(work / "backups"))
        self.cpu = min(os.sched_getaffinity(0))
        library = work / "slow_disk.so"
        subprocess.run(
            ["cc", "-shared", "-fPIC", "-O2", "-Wall", "-Wextra", "-Werror",
             "-o", str(library), str(Path(__file__).with_name("slow_disk.c")), "-ldl"],
            cwd=work, env=self.env, check=True, timeout=COMPILER_TIMEOUT_S,
        )
        self.io_env = {
            "LD_PRELOAD": str(library),
            "SLOW_HW_DISK_ROOT": str(self.data),
            "SLOW_HW_REPORT_IO": "1",
        }
        if kind == "disk":
            self.env.update(self.io_env, SLOW_HW_DELAY_IO="1")

    @contextmanager
    def process(self, command: list[str], *, port: int = 0, measure_io: bool = False,
                delay_io: bool = True, **options: Any) -> Iterator[subprocess.Popen]:
        if self.kind == "cpu":
            command = ["taskset", "-c", str(self.cpu), *command]
        env = {**self.env, "SP_PORT": str(port)}
        if measure_io:
            env.update(self.io_env)
        if not delay_io:
            env.pop("SLOW_HW_DELAY_IO", None)
        proc = subprocess.Popen(command, cwd=self.work, env=env, start_new_session=True, **options)
        stop = threading.Event()

        def limit_cpu() -> None:
            while not stop.wait(CPU_SLICE_S) and proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGSTOP)
                    stop.wait(CPU_SLICE_S)
                    os.killpg(proc.pid, signal.SIGCONT)
                except ProcessLookupError:
                    return

        limiter = None
        if self.kind == "cpu":
            limiter = threading.Thread(target=limit_cpu, daemon=True)
            limiter.start()
        try:
            yield proc
        finally:
            stop.set()
            if limiter is not None:
                limiter.join()
            if proc.poll() is None:
                # A power cut is a different test. This one ends its child
                # between accepted operations so the next start is independent.
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=CHILD_EXIT_TIMEOUT_S)

    def calibrate(self) -> dict:
        if self.kind == "cpu":
            task = "import os,time; start=time.process_time(); deadline=start+0.18\nwhile time.process_time()<deadline: pass\nprint(len(os.sched_getaffinity(0)))"
            start = time.monotonic()
            with self.process([sys.executable, "-c", task], stdout=subprocess.PIPE) as child:
                output, _ = child.communicate(timeout=CPU_CALIBRATION_TIMEOUT_S)
                assert child.returncode == 0 and output.strip() == b"1"
            duration = time.monotonic() - start
            assert duration >= 0.29, "CPU duty limit was not exercised"
            return {"cores": 1, "duty_percent": 50, "calibration_ms": round(duration * 1000)}
        if self.kind == "disk":
            probe = (
                "import os,sys,time; p=sys.argv[1]; f=os.open(p,os.O_CREAT|os.O_WRONLY,0o600); "
                "a=time.monotonic(); os.write(f,b'z'*(1024*1024)); b=time.monotonic(); "
                "os.fsync(f); c=time.monotonic(); os.close(f); f=os.open(p,os.O_RDONLY); "
                "d=time.monotonic(); os.read(f,1024*1024); e=time.monotonic(); "
                "os.close(f); os.unlink(p); print(b-a,c-b,e-d)"
            )
            with self.process(
                [sys.executable, "-c", probe, str(self.data / "calibration")],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            ) as child:
                elapsed, err = child.communicate(timeout=DISK_CALIBRATION_TIMEOUT_S)
                assert child.returncode == 0, err.decode(errors="replace")
            write_ms, sync_ms, read_ms = (float(value) * 1000 for value in elapsed.split())
            observation = IO_STATS.search(err)
            assert observation and tuple(map(int, observation.groups())) == (1024 * 1024, 1024 * 1024, 1)
            assert min(read_ms, write_ms) >= 48 and sync_ms >= 7.5, "disk byte and sync delay did not apply"
            with self.process(
                [sys.executable, "-c", probe, str(self.data / "calibration")], delay_io=False,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            ) as child:
                elapsed, err = child.communicate(timeout=DISK_CALIBRATION_TIMEOUT_S)
                assert child.returncode == 0, err.decode(errors="replace")
            observation = IO_STATS.search(err)
            assert observation and int(observation[3]) == 1
            physical_sync_ms = float(elapsed.split()[1]) * 1000
            return {"mib_per_second_per_process": 20, "sync_ms": 8,
                    "single_fsync_ms": round(physical_sync_ms, 2),
                    "calibration_ms": {"write": round(write_ms), "sync": round(sync_ms), "read": round(read_ms)}}
        return {"round_trip_delay_ms": 160, "mib_per_second_per_direction": 2}


@dataclass(frozen=True)
class HookSample:
    wall_ms: float
    cpu_ms: float
    written_bytes: int
    fsync_calls: int


def hook(limits: Limits, session: str, event: str, text: str) -> HookSample:
    field = "prompt" if event == "UserPromptSubmit" else "last_assistant_message"
    payload = json.dumps({
        "hook_event_name": event, "session_id": session, "cwd": str(limits.work), field: text,
    }).encode()
    # These hook children run serially. Waiting for the child includes its
    # reaped subprocesses (for example git), but not the parent's limiter.
    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    start = time.perf_counter()
    with limits.process(
        [sys.executable, str(HOOK), "--project", PROJECT, "--data-root", str(limits.data)],
        measure_io=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ) as proc:
        out, err = proc.communicate(payload, timeout=HTTP_TIMEOUT_S)
    elapsed = (time.perf_counter() - start) * 1000
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    cpu = (after.ru_utime - before.ru_utime + after.ru_stime - before.ru_stime) * 1000
    assert proc.returncode == 0 and b"capture failed" not in out + err, (out + err)[-1500:]
    stats = IO_STATS.search(err)
    assert stats and int(stats[3]) > 0, "the probe saw no successful in-scope fsync"
    return HookSample(elapsed, cpu, int(stats[2]), int(stats[3]))


def capture(limits: Limits, samples: int) -> tuple[dict, list[Path]]:
    """Measure fresh hook invocations. Verify the full committed reply and prompt."""
    prompts, stops = [], []
    turns: dict[str, tuple[str, str]] = {}
    for i in range(samples + 2):
        # Independent histories keep the fixed reply size and avoid a growing
        # synthetic single chat changing what the hook is being measured on.
        session = str(uuid.uuid5(uuid.NAMESPACE_URL, f"sp-slow-hardware-{i}"))
        prompt = f"slow-hardware-prompt-{i:04d}"
        opening, complete = f"slow-answer-{i:04d}-begin", f"slow-answer-{i:04d}-end"
        reply = opening + " x" * ((ANSWER_BYTES - len(opening) - len(complete) - 1) // 2) + " " + complete
        assert ANSWER_BYTES - 1 <= len(reply.encode()) <= ANSWER_BYTES
        p = hook(limits, session, "UserPromptSubmit", prompt)
        s = hook(limits, session, "Stop", reply)
        if i >= 2:
            prompts.append(p)
            stops.append(s)
        turns[session] = (prompt, reply)
    folders = [folder for _, _, folder in chatstore.iter_chats(limits.data, PROJECT)]
    by_session = {
        json.loads((folder / "meta.json").read_text(encoding="utf-8"))["session_ref"]: folder
        for folder in folders
    }
    assert len(folders) == len(turns) and set(by_session) == set(turns), "missing or duplicate captured chat"
    for session, (prompt, reply) in turns.items():
        chat = (by_session[session] / "chat.md").read_text(encoding="utf-8")
        assert chat.count(prompt) == 1 and chat.count(reply) == 1, "incomplete or duplicate captured turn"
    result: dict[str, Any] = {}
    for event, series in (("prompt", prompts), ("stop", stops)):
        syncs = [sample.fsync_calls for sample in series]
        result[event] = {
            "wall_ms": percentiles([sample.wall_ms for sample in series]),
            "cpu_ms": percentiles([sample.cpu_ms for sample in series]),
            "fsync_calls": {"min": min(syncs), "max": max(syncs), "total": sum(syncs)},
        }
    if limits.kind == "disk":
        writes = sum(sample.written_bytes for sample in stops)
        assert writes >= (ANSWER_BYTES - 1) * samples, "the measured hook did not write through the modeled disk"
        result["stop_limited_write_bytes"] = writes
    return result, folders


@dataclass(frozen=True)
class Endpoint:
    address: int
    upstream: int
    data: Path

    def request(self, path: str, *, body: dict | None = None) -> tuple[int, Any]:
        client = HTTPConnection("127.0.0.1", self.address, timeout=HTTP_TIMEOUT_S)
        headers = {"Host": f"127.0.0.1:{self.upstream}", "Origin": f"http://127.0.0.1:{self.upstream}"}
        token = self.data / "operator.token"
        if body is None and token.is_file():
            headers["Cookie"] = f"sp_operator_{self.upstream}={token.read_text().strip()}"
        if body is not None:
            headers.update({"Content-Type": "application/json", "X-SP-Via": "mcp"})
        try:
            client.request("GET" if body is None else "POST", path,
                           body=json.dumps(body) if body is not None else None, headers=headers)
            response = client.getresponse()
            return response.status, json.loads(response.read())
        finally:
            client.close()


@contextmanager
def server(limits: Limits, index: int, proxy_factory=None) -> Iterator[tuple[Endpoint, float, Any]]:
    with socket.socket() as listener, (limits.work / f"server-{index}.log").open("wb") as logfile:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        proxy = proxy_factory(port) if proxy_factory is not None else None
        if proxy is not None:
            proxy.start()
        try:
            endpoint = Endpoint(proxy.port if proxy else port, port, limits.data)
            began = time.monotonic()
            with limits.process(
                [sys.executable, "-m", "uvicorn", "--app-dir", str(ROOT / "backend"), "backend.server:app",
                 "--fd", str(listener.fileno()), "--no-access-log"],
                port=port, pass_fds=(listener.fileno(),), stdout=logfile, stderr=logfile,
            ) as proc:
                while time.monotonic() - began < START_TIMEOUT_S:
                    assert proc.poll() is None, f"server stopped before first HTTP: {logfile.name}"
                    try:
                        status, _ = endpoint.request("/api/health")
                    except (OSError, HTTPException):
                        time.sleep(SERVER_POLL_INTERVAL_S)
                    else:
                        if status == 200:
                            break
                        if status == 503 and proxy is not None:
                            time.sleep(SERVER_POLL_INTERVAL_S)
                            continue
                        raise AssertionError(f"unexpected health response {status}")
                else:
                    raise AssertionError(f"no first HTTP within {START_TIMEOUT_S}s")
                ready = (time.monotonic() - began) * 1000
                yield endpoint, ready, proxy
        finally:
            if proxy is not None:
                proxy.stop()
