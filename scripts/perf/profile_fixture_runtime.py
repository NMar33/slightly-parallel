"""Private synthetic Git histories and tmux panes for the short profile."""

import asyncio
import hashlib
import json
import os
import random
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path

import psutil
from compare import scratch_env
from terminal_poll import chatstore

from backend import termlib

SEED = 20261203
BLOB_CHUNK = 1 << 20
GIT_TIMEOUT_S = 300
COMMAND_TIMEOUT_S = 10
PROCESS_EXIT_TIMEOUT_S = 2
PROCESS_EXIT_POLL_S = 0.01
PANE_READY_POLL_S = 0.02
UNIX_SOCKET_PATH_MAX_BYTES = 108
MAX_OUTPUT_BYTES = 4096
OUTPUT_SEQUENCE_MAX = 999_999
OUTPUT_RECEIPT_BYTES = 9
OUTPUT_MARKERS = frozenset({"Q", "X", "Z"})
GIT_SIZE_DRIFT_MAX_FRACTION = 0.05
GIT_SIZE_DRIFT_MIN_BYTES = 8192
FAMILIES = (("cc-", "claude"), ("codex-", "codex"), ("oc-", "opencode"))
CREATED = "2024-01-15T12:00:00"
COMMIT_TIMESTAMP = 1705320000
# Aggregate corpus shape from the measured profile; intermediate buckets are
# synthetic. Random blob content is deterministic and deliberately resists
# compression so the object-store size, rather than checkout size, is comparable.
DEFAULT_OBJECT_BYTES = (
    401_737_728, 295_211_008, 50_331_648, 23_068_672, 15_728_640, 10_563_584,
    9_961_472, 9_437_184, 8_388_608, 6_291_456, 4_194_304, 2_097_152,
)
DEFAULT_COMMITS = (4189, 123, 103, 84, 72, 63, 52, 35, 23, 13, 7, 2)

PANE_WORKER = """
import ctypes
import sys
import termios

# This process runs the fake output loop, even when displayed under a
# synthetic agent-family name in the application's process table.
ctypes.CDLL(None).prctl(15, sys.argv[1].encode(), 0, 0, 0)
settings = termios.tcgetattr(0)
settings[3] &= ~termios.ECHO
termios.tcsetattr(0, termios.TCSANOW, settings)
sys.stdout.buffer.write(b"fixture ready\\n")
sys.stdout.buffer.flush()
for line in sys.stdin.buffer:
    words = line.split()
    if len(words) not in (3, 4) or words[0] != b"emit" or not words[1].isdigit() or words[2] not in (b"Q", b"X", b"Z"):
        continue
    count = int(words[1])
    if not 1 <= count <= 4096:
        continue
    tag = b""
    if len(words) == 4:
        if count < 9 or len(words[3]) != 6 or not words[3].isdigit():
            continue
        tag = b"M" + words[2] + words[3] + b"."
    sys.stdout.buffer.write(tag + words[2] * (count - len(tag)))
    sys.stdout.buffer.flush()
"""


@dataclass(frozen=True)
class RuntimeSpec:
    repository_commits: tuple[int, ...] = DEFAULT_COMMITS
    repository_bytes: tuple[int, ...] = DEFAULT_OBJECT_BYTES
    live_count: int = 35
    ended_count: int = 24
    shell_count: int = 5
    client_families: tuple[int, int, int] = (15, 13, 2)

    def __post_init__(self) -> None:
        if (not self.repository_commits or len(self.repository_commits) != len(self.repository_bytes)
                or any(count <= 0 for count in self.repository_commits)
                or any(amount < count for amount, count in zip(self.repository_bytes, self.repository_commits))
                or not 0 <= self.shell_count < self.live_count or self.ended_count < 0
                or any(count < 0 for count in self.client_families)
                or sum(self.client_families) != self.live_count - self.shell_count):
            raise ValueError("invalid synthetic runtime shape")


DEFAULT_RUNTIME = RuntimeSpec()
MINI_RUNTIME = RuntimeSpec(repository_commits=(3, 2), repository_bytes=(50_000, 20_000),
                           live_count=2, ended_count=1, shell_count=1, client_families=(1, 0, 0))


def runtime_env(work: Path) -> dict[str, str]:
    root = work.resolve()
    return {
        **{key: value for key, value in scratch_env().items()
           if key not in {"ENV", "BASH_ENV", "ZDOTDIR", "SHELL"}},
        "HOME": str(root), "TMPDIR": str(root),
        "XDG_CONFIG_HOME": str(root / "config"), "XDG_STATE_HOME": str(root / "state"),
        "XDG_CACHE_HOME": str(root / "cache"), "XDG_DATA_HOME": str(root / "xdg-data"),
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "SHELL": "/bin/sh",
    }


def _runtime_env(work: Path, env: Mapping[str, str] | None) -> dict[str, str]:
    return {**runtime_env(work), **{name: value for name, value in (env or {}).items()
                                  if name in {"PATH", "LANG", "LC_ALL", "TZ"}}}


def _inside(work: Path, path: Path) -> Path:
    root, child = work.resolve(), path.resolve()
    if child == root or not child.is_relative_to(root):
        raise ValueError("synthetic targets must be inside the scratch directory")
    return child


def _run(argv: list[str], env: Mapping[str, str], *, check: bool = True) -> str:
    result = subprocess.run(argv, env=env, stdin=subprocess.DEVNULL, check=check,
                            capture_output=True, text=True, timeout=COMMAND_TIMEOUT_S)
    return result.stdout.strip()


def _history(git: list[str], env: Mapping[str, str], count: int, budget: int,
             random_bytes: random.Random, newest: int) -> None:
    # Reserve an allowance for Git's commit, tree and pack/index metadata so the
    # final object-store size approximates the requested size for large corpora.
    payload = max(count, budget - count * 256)
    base, remainder = divmod(payload, count)
    with subprocess.Popen([*git, "fast-import", "--quiet", "--done", "--depth=0"],
                          env=env, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL) as import_process:
        deadline = threading.Timer(GIT_TIMEOUT_S, import_process.kill)
        deadline.start()
        try:
            stream = import_process.stdin
            if stream is None:
                raise RuntimeError("Git fast-import pipe unavailable")
            with stream:
                for index in range(count):
                    size = base + (index < remainder)
                    timestamp = newest - count + index
                    message = f"Synthetic history record {index:05d}\n".encode()
                    stream.write(f"blob\nmark :{index + 1}\ndata {size}\n".encode())
                    remaining = size
                    while remaining:
                        chunk = min(BLOB_CHUNK, remaining)
                        stream.write(random_bytes.randbytes(chunk))
                        remaining -= chunk
                    stream.write(
                        f"\ncommit refs/heads/main\ncommitter Merkhet fixture <fixture@example.invalid> "
                        f"{timestamp} +0000\ndata {len(message)}\n".encode()
                    )
                    stream.write(message)
                    stream.write(f"M 100644 :{index + 1} fixture.bin\n\n".encode())
                stream.write(b"done\n")
            if status := import_process.wait(timeout=COMMAND_TIMEOUT_S):
                raise subprocess.CalledProcessError(status, import_process.args)
        except BaseException:
            import_process.kill()
            raise
        finally:
            deadline.cancel()
            deadline.join()


def seed_git(work: Path, project_dirs: Mapping[str, Path], *, spec: RuntimeSpec = DEFAULT_RUNTIME,
             seed: int = SEED, env: Mapping[str, str] | None = None, newest: int = COMMIT_TIMESTAMP) -> dict:
    """Generate deterministic reachable history in the first synthetic project directories.

    The commits are a second apart and end just before ``newest`` (Unix time).
    """
    directories = [_inside(work, directory) for _, directory in sorted(project_dirs.items())]
    repository_count = len(spec.repository_commits)
    if len(set(directories)) != len(directories) or len(directories) < repository_count:
        raise ValueError("the Git profile requires distinct scratch project directories")
    private_env = _runtime_env(work, env)
    generator = random.Random(seed)
    report = []
    for directory, count, budget in zip(directories, spec.repository_commits, spec.repository_bytes):
        directory.mkdir(parents=True, exist_ok=True)
        if (directory / ".git").exists() or (directory / ".git").is_symlink():
            raise ValueError("scratch Git history is already initialized")
        git = ["git", "-C", str(directory), "-c", "init.templateDir=", "-c", "core.hooksPath=/dev/null",
               "-c", "commit.gpgSign=false", "-c", "gc.auto=0"]
        _run([*git, "init", "--quiet", "--initial-branch=main"], private_env)
        _history(git, private_env, count, budget, generator, newest)
        _run([*git, "reset", "--hard", "--quiet", "HEAD"], private_env)
        commits = int(_run([*git, "rev-list", "--count", "--all"], private_env))
        object_bytes = sum(path.stat().st_size for path in (directory / ".git" / "objects").rglob("*")
                           if path.is_file())
        if commits != count:
            raise RuntimeError("synthetic Git history did not contain every reachable commit")
        drift = object_bytes - budget
        tolerance = max(GIT_SIZE_DRIFT_MIN_BYTES, int(budget * GIT_SIZE_DRIFT_MAX_FRACTION))
        if abs(drift) > tolerance:
            raise RuntimeError(f"synthetic Git object-store size {object_bytes} differs from {budget} bytes "
                               f"by more than {tolerance} bytes")
        report.append({"commits": commits, "object_bytes": object_bytes, "target_object_bytes": budget,
                       "object_bytes_drift": drift, "object_bytes_tolerance": tolerance})
    commit_sizes = [row["commits"] for row in report]
    object_sizes = [row["object_bytes"] for row in report]
    return {"repositories": len(report), "commits": sum(commit_sizes),
            "commits_median": statistics.median(commit_sizes), "commits_max": max(commit_sizes),
            "object_bytes": sum(object_sizes), "object_bytes_median": statistics.median(object_sizes),
            "object_bytes_max": max(object_sizes), "target_object_bytes": sum(spec.repository_bytes),
            "object_bytes_drift": sum(row["object_bytes_drift"] for row in report), "per_repository": report}


@dataclass(frozen=True)
class ProfileTerminals:
    env: dict[str, str]
    live_ids: tuple[str, ...]
    expected_links: dict[str, str]
    families: dict[str, int]
    tmux: tuple[str, ...]

    async def terminal_output(self, nbytes: int, *, marker: str = "Q", sequence: int | None = None) -> None:
        """Send one fake output burst, optionally with an in-band receipt."""
        if type(nbytes) is not int or not 1 <= nbytes <= MAX_OUTPUT_BYTES:
            raise ValueError("synthetic terminal output size outside its bound")
        if marker not in OUTPUT_MARKERS:
            raise ValueError("unsupported synthetic terminal output marker")
        payload = f"emit {nbytes} {marker}"
        if sequence is not None:
            if type(sequence) is not int or not 0 <= sequence <= OUTPUT_SEQUENCE_MAX or nbytes < OUTPUT_RECEIPT_BYTES:
                raise ValueError("synthetic terminal receipt requires nine bytes and a six-digit sequence")
            payload += f" {sequence:06d}"
        target = f"{termlib.PREFIX}{self.live_ids[0]}:0.0"
        await asyncio.to_thread(
            _run, [*self.tmux, "send-keys", "-t", target, "-l", payload,
                   ";", "send-keys", "-t", target, "Enter"], self.env,
        )


def _running(process: psutil.Process) -> bool:
    try:
        return process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def _stop_private_tmux(tmux: tuple[str, ...], env: Mapping[str, str],
                       socket: Path, processes: list[psutil.Process]) -> None:
    try:
        if socket.exists():
            _run([*tmux, "kill-server"], env, check=False)
    finally:
        # Each Process caches its birth time; psutil will refuse a reused PID.
        for process in reversed(processes):
            try:
                if _running(process):
                    process.kill()
            except psutil.NoSuchProcess:
                pass
        deadline = time.monotonic() + PROCESS_EXIT_TIMEOUT_S
        while any(_running(process) for process in processes):
            if time.monotonic() >= deadline:
                raise RuntimeError("private tmux did not release all synthetic processes")
            time.sleep(PROCESS_EXIT_POLL_S)


def _live_agents(agents: Mapping[str, str], spec: RuntimeSpec) -> list[tuple[str, str]]:
    pairs = []
    for (prefix, family), count in zip(FAMILIES, spec.client_families, strict=True):
        matching = [agent for agent in sorted(agents) if agent.startswith(prefix)]
        if len(matching) < count:
            raise ValueError(f"synthetic profile has too few agents of the {family} family")
        pairs.extend((agent, family) for agent in matching[:count])
    return pairs + [("", "sh")] * spec.shell_count


def _verify_live_panes(tmux: tuple[str, ...], env: Mapping[str, str], wanted: dict[str, str]) -> None:
    deadline = time.monotonic() + COMMAND_TIMEOUT_S
    while time.monotonic() < deadline:
        rows = _run([*tmux, "list-panes", "-a", "-F", "#{session_name} #{pane_dead} #{pane_current_command}"], env)
        if set(rows.splitlines()) == {f"{termlib.PREFIX}{sid} 0 {family}" for sid, family in wanted.items()}:
            return
        time.sleep(PANE_READY_POLL_S)
    raise RuntimeError("synthetic terminals did not contain every live pane and expected program family")


@contextmanager
def terminals(work: Path, data: Path, project_dirs: Mapping[str, Path], agents: Mapping[str, str], *,
              env: Mapping[str, str] | None = None,
              spec: RuntimeSpec = DEFAULT_RUNTIME, mux: Path | None = None) -> Iterator[ProfileTerminals]:
    """Register deterministic synthetic tabs and own all of their live programs.

    ``mux`` is an existing folder of the caller's for the private tmux socket; it stays.
    Without one a temporary folder is made and removed.
    """
    data = _inside(work, data)
    directories = {code: _inside(work, path) for code, path in project_dirs.items()}
    if not directories or any(project not in directories for project in agents.values()):
        raise ValueError("the terminal profile requires synthetic project chats")
    live_agents = _live_agents(agents, spec)
    linked = {agent for agent, _ in live_agents}
    ended_agents = iter(agent for agent in sorted(agents) if agent not in linked)
    private_env = _runtime_env(work, env)
    executable = shutil.which("tmux", path=private_env.get("PATH", os.defpath))
    if not executable:
        raise RuntimeError("the synthetic terminal profile requires tmux")
    default_project = min(directories)
    ids = tuple(f"tprofile{slot:04d}" for slot in range(spec.live_count + spec.ended_count))
    program_dir = work.resolve() / "programs"
    program_dir.mkdir()
    for _, family in FAMILIES:
        (program_dir / family).symlink_to(sys.executable)
    with nullcontext(str(mux)) if mux else tempfile.TemporaryDirectory(prefix="mux-", dir=work) as private:
        private_env["TMUX_TMPDIR"] = private
        sockets = Path(private) / f"tmux-{os.getuid()}"
        sockets.mkdir(mode=0o700)
        suffix = hashlib.sha1(str(data).encode(), usedforsecurity=False).hexdigest()[:8]
        socket = sockets / f"{termlib.SOCKET}-{suffix}"
        if len(os.fsencode(socket)) >= UNIX_SOCKET_PATH_MAX_BYTES:
            raise ValueError("synthetic work directory is too deep for its private tmux socket")
        tmux = (executable, "-S", str(socket), "-f", os.devnull)
        processes = []
        expected_links = {}
        try:
            for slot, sid in enumerate(ids):
                live = slot < spec.live_count
                agent, family = live_agents[slot] if live else (next(ended_agents, ""), "")
                project = agents[agent] if agent else default_project
                directory = directories[project]
                if agent:
                    meta = chatstore.folder(data, project, agent) / "meta.json"
                    existing = json.loads(meta.read_text(encoding="utf-8"))
                    meta.write_text(json.dumps({**existing, "terminal": sid}), encoding="utf-8")
                expected_links[sid] = agent
                if live:
                    argv = (["/bin/sh", "-i"] if family == "sh" else
                            [str(program_dir / family), "-u", "-c", PANE_WORKER, family])
                    pids = _run([*tmux, "new-session", "-d", "-P", "-F", "#{pid} #{pane_pid}",
                                 "-s", termlib.PREFIX + sid, "-c", str(directory), *argv], private_env)
                    for pid in map(int, pids.split()):
                        process = psutil.Process(pid)
                        if process not in processes:
                            processes.append(process)
                termlib.put(data, {
                    "id": sid, "backend": "tmux", "kind": "shell", "role": "chat" if agent else "shell",
                    "project": project, "cwd": str(directory), "label": f"profile-{slot:02d}",
                    "agent_id": agent, "asleep": False, "created": CREATED,
                })
            live_ids = ids[:spec.live_count]
            wanted = dict(zip(live_ids, (family for _, family in live_agents), strict=True))
            _verify_live_panes(tmux, private_env, wanted)
            yield ProfileTerminals(private_env, live_ids, expected_links, dict(Counter(wanted.values())), tmux)
        finally:
            _stop_private_tmux(tmux, private_env, socket, processes)
