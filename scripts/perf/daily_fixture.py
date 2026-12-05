"""Isolated startup and terminal fixture for the daily performance check."""

import hashlib
import json
import os
import shutil
import subprocess
import time
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import httpx
import psutil
from compare import AGENT_COUNT, log_rows, request, scratch_env, seed_load
from profile_support import WrongColdTabs, verify_tabs
from terminal_poll import app_settings, bench_chat, server

from backend import termlib

TAB_COUNT = 50
PLAIN_TABS = 4
COMMAND_TIMEOUT_S = 5


def startup_milestones(log: Path, started_wall: float) -> dict[str, float]:
    """Read the existing independent startup milestones from the scratch server."""
    if not log.exists():
        return {}
    timings = {}
    analytics_failed = False
    # The load can rotate the regular log before the run ends.
    rotated = sorted(log.parent.glob(f"{log.name}.[0-9]"), reverse=True)
    for row in (entry for path in (*rotated, log) for entry in log_rows(path)):
        message = row.get("msg", "")
        elapsed_ms = (row["ts"] - started_wall) * 1000
        if message == "git logs warm: 1 repositories":
            timings.setdefault("cold_git_ready_ms", elapsed_ms)
        elif message == "task statistics not warmed":
            analytics_failed = True
        elif message == "task statistics warm" and not analytics_failed:
            timings.setdefault("cold_analytics_ready_ms", elapsed_ms)
        if len(timings) == 2:
            break
    return timings


def _run(command: list[str], env: dict[str, str], *, check: bool = True):
    return subprocess.run(command, env=env, check=check, capture_output=True, text=True, timeout=COMMAND_TIMEOUT_S)


def _seed_repo(directory: Path, env: dict[str, str]) -> None:
    git = ["git", "-C", str(directory), "-c", "init.templateDir=", "-c", "core.hooksPath=/dev/null",
           "-c", "commit.gpgSign=false", "-c", "user.name=Merkhet fixture", "-c", "user.email=fixture@example.invalid"]
    _run([*git, "init", "--quiet"], env)
    _run([*git, "commit", "--quiet", "--allow-empty", "-m", "Synthetic fixture commit"], env)


@contextmanager
def _panes(work: Path, data: Path, env: dict[str, str]):
    tmux = shutil.which("tmux", path=env.get("PATH", os.defpath))
    # The child derives the same private socket from the unique data root.
    socket_root = work / "mux" / f"tmux-{os.getuid()}"
    socket_root.mkdir(mode=0o700, parents=True)
    # Match termlib.socket_of's new socket name without consulting the parent's
    # environment for legacy sockets. The scratch directory starts empty.
    suffix = hashlib.sha1(str(data.resolve()).encode(), usedforsecurity=False).hexdigest()[:8]
    socket = socket_root / f"{termlib.SOCKET}-{suffix}"
    expected_links = {}
    plain_ids = []
    try:
        for slot in range(TAB_COUNT):
            sid = termlib.new_id()
            agent = f"cc-{slot:08x}" if slot < AGENT_COUNT else ""
            expected_links[sid] = agent
            directory = work / "shell"
            if agent:
                meta = bench_chat(data, slot) / "meta.json"
                row = json.loads(meta.read_text(encoding="utf-8"))
                meta.write_text(json.dumps({**row, "terminal": sid, "cwd": str(directory)}), encoding="utf-8")
            backend = "plain"
            if slot < PLAIN_TABS:
                plain_ids.append(sid)
            elif tmux:
                _run([tmux, "-S", str(socket), "-f", "/dev/null", "new-session", "-d", "-s",
                      termlib.PREFIX + sid, "-c", str(directory), "/bin/sh"], env)
                backend = "tmux"
            termlib.put(data, {
                "id": sid, "backend": backend, "kind": "shell", "project": "bench",
                "cwd": str(directory), "label": f"bench-{slot}", "agent_id": agent, "asleep": False,
                "created": datetime.now().isoformat(),
            })
        yield plain_ids, expected_links, TAB_COUNT - PLAIN_TABS if tmux else 0
    finally:
        if tmux and socket.exists():
            _run([tmux, "-S", str(socket), "kill-server"], env)


@dataclass(frozen=True)
class DailyFixture:
    api: httpx.AsyncClient
    base: str
    process: psutil.Process
    data: Path
    log: Path
    ultra: Path
    plain_ids: list[str]
    expected_links: dict[str, str]
    startup: dict[str, float]
    tmux_count: int

    def collect_startup(self) -> dict[str, float]:
        """Capture warm-up evidence without delaying the measured workload."""
        self.startup.update(startup_milestones(self.log, self.startup["started_wall"]))
        return dict(self.startup)


@asynccontextmanager
async def fixture(tree: Path, work: Path, today: datetime | None = None):
    """Seed the tabs before ASGI startup, then measure the first HTTP reads."""
    work = work.resolve()
    work.mkdir(parents=True, exist_ok=True)
    if today is None:
        today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    data = seed_load(work, today)
    env = {
        **scratch_env(),
        "HOME": str(work),
        "TMPDIR": str(work),
        "TMUX_TMPDIR": str(work / "mux"),
        "XDG_CONFIG_HOME": str(work / "config"),
        "XDG_STATE_HOME": str(work / "state"),
        "XDG_CACHE_HOME": str(work / "cache"),
        "XDG_DATA_HOME": str(work / "xdg-data"),
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    _seed_repo(work / "shell", env)
    app_settings.save(data, {
        "monitor.ultra_log": True, "backup.enabled": False,
        "terminal.enabled": True, "terminal.keep": "plain", app_settings.TERMINAL_SESSION_LIMIT: TAB_COUNT,
    })
    startup: dict[str, float] = {}
    log = work / "logs" / "sp.log"
    with _panes(work, data, env) as (plain_ids, expected_links, tmux_count):
        async with server(work, data, tree=tree, inherited_env=env, startup=startup) as (api, base, process):
            began = time.perf_counter()
            response = await request(api, "/api/terminal/tabs")
            startup["cold_tabs_ms"] = (time.perf_counter() - began) * 1000
            try:
                payload = response.json()
            except ValueError as exc:
                raise WrongColdTabs("scratch tabs response was not valid JSON") from exc
            verify_tabs(payload.get("tabs") if isinstance(payload, dict) else None, expected_links)
            sample = DailyFixture(api, base, process, data, log, log.parent / "ultralog",
                                  plain_ids, expected_links, startup, tmux_count)
            sample.collect_startup()
            try:
                yield sample
            finally:
                sample.collect_startup()
