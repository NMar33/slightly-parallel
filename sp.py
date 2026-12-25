#!/usr/bin/env python3
"""sp.py — start, stop and watch Slightly Parallel, on Linux, macOS and Windows.

    python3 sp.py run [--prod]      in the foreground: dev (backend + Vite
                                         hot reload) or prod (built UI, one port)
    python3 sp.py up [--dev]        in the background, restarted if it crashes
    python3 sp.py down              stop the background one
    python3 sp.py restart           down + up in the same mode
    python3 sp.py status            supervisor · health · terminal
    python3 sp.py logs              follow the server log
    python3 sp.py terminal on|off   the embedded terminal: a setting of
                                         the running server, no restart
    python3 sp.py open              open the app in the browser, starting the
                                         server first when it is not running
    python3 sp.py window [menu|off] the terminal in a window of its own, apart
                                         from the browser (Electron, installed
                                         into desktop/ on the first start); on
                                         Linux `menu` adds it to the applications
                                         menu, `off` removes it
    python3 sp.py autostart on|off  start the server when you log in
    python3 sp.py shortcut [off]    a desktop and menu shortcut that runs open
    python3 sp.py report            one file to send when something is wrong
    python3 sp.py export messages   write messages as UTF-8 CSV to standard output
    python3 sp.py check             is it working: the #sp checks, also with the server down
    python3 sp.py program add NAME --about "one line" | list | revoke NAME
                                         connect a program (the test hub) to
                                         the running server: its key, key file
                                         and MCP config; revoke its key

`./sp.sh …` and `./run.sh …` (Linux, macOS) and `sp …` (Windows,
sp.cmd) run this file. Configuration comes from .env (see .env.example):
SP_DATA_ROOT (SCAN_DATA_ROOT and DATA_ROOT still read; else the shipped
~/.slightly-parallel), HOST (127.0.0.1), SP_PORT (SCAN_PORT, PORT; 8123),
VITE_PORT (5173). State lives in .sp/ (git-ignored).

Standard library only: it runs before the backend's own environment exists,
and creates it. Requirements: Python 3.11+. A release ships the UI built
(frontend/dist); Node 20+ with npm is needed only to rebuild it, and for
the hot-reload start.
"""

from __future__ import annotations

import errno
import os
import runpy
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from contextlib import ExitStack
from functools import cache
from pathlib import Path
from typing import NoReturn

ROOT = Path(__file__).resolve().parent

# UTF-8 out, here and in every process this starts. Under `sp up` the output
# goes to server.log, and Windows would write it in the locale's code page:
# cp932 or cp949 cannot encode the "—" of the launcher's lines, and the start
# died before any server ran. A home path in another alphabet did the same.
os.environ["PYTHONUTF8"] = "1"
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except (AttributeError, ValueError, OSError):
        pass


STATE = ROOT / ".sp"
PID_FILE = STATE / "supervisor.pid"
MODE_FILE = STATE / "mode"
LOG_FILE = STATE / "server.log"
APP_LOG = STATE / "sp.log"
ENV_FILE = ROOT / ".env"
CHILDREN = STATE / "children"      # the servers of the current run, one pid a line
WINDOWS = os.name == "nt"
# In the environment of a started server, in seconds of the epoch: when the old one was asked to stop, and when it was
# gone or `up` began. backend/startphases.py takes them for the record of the start.
STOP_AT, LAUNCH_AT = "SP_SUPERVISOR_STOP_AT", "SP_SUPERVISOR_LAUNCH_AT"
# How long a server has to stop by itself once it was asked, before it is killed. This is the one place for the number:
# the server gets it in its environment under this name (backend/config.py) and plans its stop below it.
STOP_TIMEOUT_S = 10.0
STOP_TIMEOUT = "SP_STOP_TIMEOUT_S"
STOP_POLL_S = 0.1
RUN_END_S = 1.0         # for `sp.py run` to end after the last of its servers has


def say(msg: str) -> None:
    print(f"[sp] {msg}", flush=True)


def fail(msg: str) -> NoReturn:
    print(f"[sp] ERROR: {msg}", file=sys.stderr, flush=True)
    sys.exit(1)


def python_hint() -> str:
    """How to get a supported Python on this system, in one clause. The
    launcher picks it up by itself afterwards (sp.sh, sp.cmd look for
    python3.14 … python3.11 first)."""
    if WINDOWS:
        return "install Python 3.12 from https://www.python.org/downloads/windows/ and start again"
    if sys.platform == "darwin":
        return ("install it with brew install python@3.12, or from https://www.python.org/downloads/macos/, "
                "and start again")
    try:
        release = Path("/etc/os-release").read_text(encoding="utf-8").lower()
    except OSError:
        release = ""
    if "ubuntu" in release or "debian" in release:
        # Ubuntu 22.04 ships 3.10: python3.12 comes from the deadsnakes PPA there.
        return ("install it with sudo apt install python3.12 python3.12-venv (on Ubuntu 22.04 first: "
                "sudo add-apt-repository ppa:deadsnakes/ppa), and start again")
    if "fedora" in release or "rhel" in release:
        return "install it with sudo dnf install python3.12, and start again"
    return "install Python 3.12 (https://www.python.org/downloads/) and start again"


# The backend modules may use features unavailable in an older interpreter.
if sys.version_info < (3, 11):  # noqa: UP036 — this file runs before enforcing the minimum
    fail(f"Python 3.11+ is needed, this is {sys.version.split()[0]} — {python_hint()}")

_address = runpy.run_path(str(ROOT / "backend" / "backend" / "server_address.py"))
DEFAULT_HOST = _address["DEFAULT_HOST"]
server_port = _address["server_port"]
url_host = _address["url_host"]
_data_root = runpy.run_path(str(ROOT / "backend" / "backend" / "data_root.py"))
_home_data_root = _data_root["home_data_root"]
named_data_root = _data_root["named_data_root"]
read_launcher_env = _data_root["read_launcher_env"]


# --------------------------------------------------------------------- .env


def read_env() -> dict[str, str]:
    try:
        return read_launcher_env(ENV_FILE)
    except UnicodeDecodeError as exc:
        sys.exit(f"[sp] .env is not UTF-8 (byte {exc.start}): save it as UTF-8 and run sp again")


def env_set(key: str, value: str) -> None:
    """Upsert one line of .env, keep the rest."""
    lines = ENV_FILE.read_text(encoding="utf-8").splitlines() if ENV_FILE.exists() else []
    lines = [ln for ln in lines if not ln.startswith(f"{key}=")]
    lines.append(f'{key}="{value}"')
    # This process's own temp name: two launchers at once (start and a
    # stop, or two terminals) shared env.tmp, and one replace found none.
    tmp = STATE / f"env.{os.getpid()}.{threading.get_ident()}.tmp"
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    # Windows refuses to replace a file another replace or a reader holds
    # for a moment (PermissionError): try again for a second, as
    # hookshared.replace_file does.
    for attempt in range(40):
        try:
            os.replace(tmp, ENV_FILE)
            return
        except PermissionError:
            if attempt == 39:
                tmp.unlink(missing_ok=True)
                raise
            time.sleep(0.025)


def settings() -> dict[str, str]:
    """Environment with .env laid over it — .env wins, as when bash sourced it."""
    return {**os.environ, **read_env()}


def base_url() -> str:
    e = settings()
    port = server_port(e)
    return f"http://{url_host(e.get('HOST') or DEFAULT_HOST)}:{port}"


def app_url() -> str:
    return f"http://127.0.0.1:{settings().get('VITE_PORT') or '5173'}"


def health() -> str:
    try:
        with urllib.request.urlopen(f"{base_url()}/api/health", timeout=2) as r:
            return r.read().decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 — no answer is the answer
        return ""


# ---------------------------------------------------------------- processes


def venv_python() -> Path:
    v = ROOT / "backend" / ".venv"
    return v / "Scripts" / "python.exe" if WINDOWS else v / "bin" / "python"


def npm() -> str:
    found = shutil.which("npm")
    if not found:
        fail("npm not found — install Node 20+ (https://nodejs.org) and open a new terminal")
    return found  # type: ignore[return-value]


def alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if WINDOWS:
        import ctypes
        k = ctypes.windll.kernel32  # type: ignore[attr-defined]
        h = k.OpenProcess(0x1000, False, pid)          # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k.GetExitCodeProcess(h, ctypes.byref(code))
        k.CloseHandle(h)
        return bool(ok) and code.value == 259          # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # A process that has ended answers the signal until its parent has waited for it: Z, or X. The rule of
    # hookshared._started_ticks; sp.py does not load hookshared for it.
    return not system_says(pid, 0, "state=").startswith(("Z", "X"))


def stop_tree(pid: int, force: bool = False) -> None:
    """Stop a process and everything it started."""
    if WINDOWS:
        # taskkill without /F only asks windows to close; console servers have
        # none, so on Windows a stop is always forced.
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return
    try:
        os.killpg(pid, signal.SIGKILL if force else signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass


def spawn(args: list[str], **kw) -> subprocess.Popen:
    """Start one server as the head of its own group, so stopping it stops
    what it started too (npm → sh → node vite → esbuild)."""
    if WINDOWS:
        kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
        if Path(sys.executable).name.lower() == "pythonw.exe":
            # Started without a console (at login, from the shortcut): a
            # console child would open its own window, and closing that
            # window killed the server.
            kw["creationflags"] |= subprocess.CREATE_NO_WINDOW  # type: ignore[attr-defined]
    else:
        kw["process_group"] = 0
    # Its own group is not the terminal's foreground group, so a read of the
    # keyboard would stop it (Vite reads it for its shortcuts). It gets none.
    kw.setdefault("stdin", subprocess.DEVNULL)
    return subprocess.Popen(args, **kw)


def system_says(pid: int, field: int, column: str) -> str:
    """One fact about a process: a field of /proc/<pid>/stat, counted after the name, or a column of ps where there
    is no /proc (macOS). "" where it cannot be read."""
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as f:
            # "pid (name) state ppid …"
            return f.read().rsplit(")", 1)[1].split()[field]
    except (OSError, IndexError):
        pass
    try:
        # In the C locale: a start time is compared with one written by a
        # LaunchAgent (no locale), and ps spells the date by the locale.
        got = subprocess.run(["ps", "-o", column, "-p", str(pid)], capture_output=True, text=True,
                             timeout=5, env={**os.environ, "LC_ALL": "C"})
        return " ".join(got.stdout.split())
    except (OSError, subprocess.SubprocessError):
        return ""


def proc_start(pid: int) -> str:
    """When a process started, as the system counts it. A pid alone is not a
    process: after a restart of the computer the number belongs to someone
    else. "" where it cannot be read."""
    if pid <= 0:
        return ""
    if WINDOWS:
        import ctypes
        from ctypes import wintypes
        k = ctypes.windll.kernel32  # type: ignore[attr-defined]
        h = k.OpenProcess(0x1000, False, pid)
        if not h:
            return ""
        made, a, b, c = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
        ok = k.GetProcessTimes(h, ctypes.byref(made), ctypes.byref(a), ctypes.byref(b), ctypes.byref(c))
        k.CloseHandle(h)
        return f"{made.dwHighDateTime}:{made.dwLowDateTime}" if ok else ""
    return system_says(pid, 19, "lstart=")      # /proc: in clock ticks since boot


def command_of(pid: int) -> str:
    """The command line a process runs ("" where it cannot be read)."""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return f.read().replace(b"\0", b" ").decode("utf-8", "replace").strip()
    except OSError:
        pass
    if WINDOWS:
        return ""
    try:
        got = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
        return got.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


# What a process of Slightly Parallel's runs — for a pid file written before the start
# time was kept beside the pid.
OUR_COMMANDS = ("sp.py", "backend.server", "npm run dev", "npm run build", "vite")


def stamp(pid: int) -> str:
    """A pid as the state files keep it: with when it started."""
    return f"{pid} {proc_start(pid)}".strip()


def read_pids(path: Path) -> list[tuple[int, str]]:
    """(pid, its recorded start) for each line of a state file."""
    out: list[tuple[int, str]] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
        pid, _, started = line.strip().partition(" ")
        if pid.isdigit():
            out.append((int(pid), started.strip()))
    return out


def ours(pid: int, started: str) -> bool:
    """Is the live process `pid` the one a state file recorded?

    The files outlive a power cut; the processes do not, and the numbers are
    handed out again. Stopping "pid 4321" then stops whoever has it now —
    and its whole group. So: the same start time as recorded; for a file
    from before starts were recorded, a command line that is Slightly Parallel's.
    """
    if not alive(pid):
        return False
    if started:
        return proc_start(pid) == started
    command = command_of(pid)
    if not command:
        return WINDOWS   # nothing to judge by there: as before, the pid is trusted
    return any(mark in command for mark in OUR_COMMANDS)


def run_of(server: int) -> int:
    """The `sp.py run` that started this server and is still there to stop it; 0 for a server left behind.
    Windows: 0, a stop there is forced and nobody's to wait for."""
    parent = "" if WINDOWS else system_says(server, 1, "ppid=")
    return int(parent) if parent.isdigit() and "sp.py run" in command_of(int(parent)) else 0


def signal_run(run: int, what: int) -> None:
    """To this one process: its group is the supervisor's, or the terminal's."""
    try:
        os.kill(run, what)
    except (ProcessLookupError, PermissionError):
        pass


def wait_gone(pids: list[int], deadline: float) -> list[int]:
    """Wait for these processes to end, no longer than they take; those still there at the deadline."""
    while (left := [pid for pid in pids if alive(pid)]) and time.monotonic() < deadline:
        time.sleep(STOP_POLL_S)
    return left


def stop_children(deadline: float | None = None, *, runs_asked: bool = False) -> None:
    """Stop the servers a run recorded: each stops by itself until the deadline, and is killed only after it.

    A server whose `sp.py run` is there is stopped by that one: the run is asked, not the server, or the server would
    get a second SIGTERM in the middle of its stop. `runs_asked`: the runs have had their signal already. A server
    whose run is gone (killed, crashed, or ended meanwhile) is asked here.
    """
    if deadline is None:
        deadline = time.monotonic() + STOP_TIMEOUT_S
    servers = [pid for pid, started in read_pids(CHILDREN) if ours(pid, started)]
    owner = {pid: run_of(pid) for pid in servers}
    runs = sorted({run for run in owner.values() if run})
    if not runs_asked:
        for run in runs:
            signal_run(run, signal.SIGTERM)
    asked: set[int] = set()
    while servers and time.monotonic() < deadline:
        for pid in servers:
            if pid not in asked and not alive(owner[pid]):
                asked.add(pid)
                stop_tree(pid)
        time.sleep(STOP_POLL_S)
        servers = [pid for pid in servers if alive(pid)]
    for pid in servers:
        stop_tree(pid, force=True)
    # The run ends by itself when its servers have, and takes with it what they left in their groups (vite under npm).
    for run in wait_gone(runs, time.monotonic() + RUN_END_S):
        signal_run(run, signal.SIGKILL)
    CHILDREN.unlink(missing_ok=True)


def detached(args: list[str], log: Path) -> int:
    """Start a process that outlives this terminal, in its own group."""
    out = open(log, "ab")  # noqa: SIM115 — the child keeps it
    kw: dict = {"stdin": subprocess.DEVNULL, "stdout": out, "stderr": subprocess.STDOUT, "cwd": ROOT}
    if WINDOWS:
        kw["creationflags"] = (subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS  # type: ignore[attr-defined]
                               | subprocess.CREATE_NO_WINDOW)  # type: ignore[attr-defined]
    else:
        kw["start_new_session"] = True
    return subprocess.Popen(args, **kw).pid


def supervisor_pid() -> int:
    """The supervisor's pid; 0 when there is none — a pid file whose process
    is gone, or is someone else's by now, is removed."""
    for pid, started in read_pids(PID_FILE)[:1]:
        if ours(pid, started):
            return pid
    PID_FILE.unlink(missing_ok=True)
    return 0


def running() -> bool:
    return alive(supervisor_pid())


# --------------------------------------------------------------------- run


def _connect_host(host: str) -> str:
    """Use the matching loopback address when the server binds all interfaces."""
    return {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)


def port_free(host: str, port: int) -> bool:
    """Check each address asyncio will bind, with a connect probe for
    listeners a bind can miss on macOS."""
    import socket

    try:
        addresses = set(socket.getaddrinfo(host or None, port, type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE))
    except OSError:
        return False
    available = False
    for family, kind, protocol, _, addr in addresses:
        try:
            listener = socket.socket(family, kind, protocol)
        except OSError:
            continue  # asyncio also skips families it cannot create
        with listener:
            if family == socket.AF_INET6:
                # asyncio binds IPv6-only even where a wildcard socket would
                # otherwise claim the matching IPv4 port as well.
                listener.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            if WINDOWS:
                exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
                if exclusive is not None:
                    listener.setsockopt(socket.SOL_SOCKET, exclusive, 1)
            else:
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                listener.bind(addr)
            except OSError as exc:
                if exc.errno == errno.EADDRNOTAVAIL:
                    continue  # address family unavailable, like asyncio
                return False
            with socket.socket(family, kind, protocol) as client:
                client.settimeout(0.5)
                try:
                    if client.connect_ex((_connect_host(str(addr[0])), *addr[1:])) == 0:
                        return False
                except OSError:
                    pass
            available = True
    return available


def prebuilt_ui() -> bool:
    """The UI as a release ships it: built, under frontend/dist."""
    return (ROOT / "frontend" / "dist" / "index.html").is_file()


def node_major() -> tuple[str, int] | None:
    """(the version string, its major) of the node on PATH; None without one."""
    node = shutil.which("node")
    if not node:
        return None
    try:
        version = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=10).stdout.strip()
        return version, int(version.lstrip("v").split(".")[0])
    except (OSError, ValueError, subprocess.SubprocessError):
        return "", 99   # an odd build that answers differently is not stopped here


def builds_ui(dev: bool) -> bool:
    """Whether this start builds the UI: the hot-reload start always; a
    production start only when frontend/dist is missing, or SP_REBUILD_UI
    is set. A release ships the build, and rebuilding it on every start
    would change tracked files under the user's feet (the next git pull
    would refuse)."""
    if dev or not prebuilt_ui():
        return True
    return (settings().get("SP_REBUILD_UI") or "").lower() in ("1", "true", "yes", "on")


def check_python_prerequisites() -> None:
    import tarfile
    if not hasattr(tarfile, "data_filter"):
        # Restoring a backup unpacks it with tarfile's safety filter, which
        # Python 3.11.0–3.11.3 does not have.
        fail(f"Python 3.11.4+ is needed, this is {sys.version.split()[0]} — {python_hint()}")
    if not venv_python().exists():
        import importlib.util
        # `python -m venv` needs ensurepip to give the environment its pip.
        if not importlib.util.find_spec("ensurepip") or not importlib.util.find_spec("venv"):
            fail("Python's venv module is missing — on Debian or Ubuntu: sudo apt install python3-venv")


def preflight(dev: bool) -> None:
    """Check the first-start requirements before spending time installing."""
    check_python_prerequisites()
    if builds_ui(dev):
        # Node builds the UI; with the release's build in place it is optional.
        npm()
        got = node_major()
        if got is None:
            fail("node not found — install Node 20+ (https://nodejs.org) and open a new terminal")
        if got[1] < 20:
            fail(f"Node 20+ is needed, this is {got[0]} — install a newer Node (https://nodejs.org)")
    e = settings()
    host = e.get("HOST") or DEFAULT_HOST
    if host.lower() not in ("127.0.0.1", "localhost", "::1") and (e.get("SP_ALLOW_LAN") or "").lower() not in ("1", "true", "yes", "on"):
        fail(f"HOST={host} opens Slightly Parallel to the network, and Slightly Parallel has no login — leave HOST unset, or add SP_ALLOW_LAN=1 to .env to start anyway")
    port = int(server_port(e))
    if not port_free(host, port):
        fail(f"port {port} is already in use — stop what is using it, or set SP_PORT=<another port> in .env")
    if dev:
        vite = int(e.get("VITE_PORT") or "5173")
        if not port_free("127.0.0.1", vite):
            fail(f"port {vite} (the hot-reload UI) is already in use — stop what is using it, or set VITE_PORT=<another port> in .env")


def backend_packages() -> tuple[Path, Path]:
    """(the exact versions if the repository has them, the ranges they came from)."""
    return ROOT / "backend" / "requirements.lock", ROOT / "backend" / "requirements.txt"


def _mark_text(mark: Path) -> str:
    """What an install mark holds; a mark written under the working title's
    name (.merkhet-…) still counts, so a rename does not reinstall everything."""
    old = mark.with_name(mark.name.replace(".sp-", ".merkhet-", 1))
    for p in (mark, old):
        if p.is_file():
            return p.read_text(encoding="utf-8").strip()
    return ""


# The newest Python the backend's packages ship ready-built for: DuckDB has
# no wheel for a Python newer than this, and building it from source fails
# on a machine without a C++ toolchain (a Windows runner with 3.15 did).
NEWEST_PYTHON = (3, 14)
OLDEST_PYTHON = (3, 11)


def base_python(version: tuple[int, int] | None = None) -> list[str]:
    """The interpreter to make the environment with: this one when its
    version is supported, else the newest supported one found on the
    machine (the py launcher on Windows, python3.1x elsewhere)."""
    if OLDEST_PYTHON <= (version or tuple(sys.version_info[:2])) <= NEWEST_PYTHON:
        return [sys.executable]
    versions = [(3, m) for m in range(NEWEST_PYTHON[1], OLDEST_PYTHON[1] - 1, -1)]
    py = shutil.which("py") if os.name == "nt" else None
    for major, minor in versions:
        exe = py or shutil.which(f"python{major}.{minor}")
        if not exe:
            continue
        found = [exe, f"-{major}.{minor}"] if py else [exe]
        if subprocess.run([*found, "-c", "import venv, ensurepip"], capture_output=True).returncode == 0:
            return found
    fail(f"Python {sys.version.split()[0]} is newer than the backend's packages are built for "
         f"(DuckDB has none past {NEWEST_PYTHON[0]}.{NEWEST_PYTHON[1]}). Install Python "
         f"{NEWEST_PYTHON[0]}.{NEWEST_PYTHON[1]} from https://www.python.org and start again: "
         "the launcher picks it.")
    raise SystemExit(1)


def install_backend() -> bool:
    """The backend's environment: made once, its packages installed once and
    again when the list of them changed — the way the UI's are. (pip ran on
    every start, and on every restart after a crash: seconds each time, and
    a question to the network.) From requirements.lock, the exact versions
    the tests ran on; from requirements.txt when there is no lock, or when
    the lock does not install on this system. True when pip ran."""
    import hashlib
    py = venv_python()
    fresh = not py.exists()
    if fresh:
        base = base_python()
        print(f"[run] creating backend/.venv with {' '.join(base)} ...", flush=True)
        subprocess.run([*base, "-m", "venv", str(ROOT / "backend" / ".venv")], check=True)
    lock, ranges = backend_packages()
    source = lock if lock.is_file() else ranges
    mark = ROOT / "backend" / ".venv" / ".sp-requirements"
    want = hashlib.sha256(source.read_bytes()).hexdigest()
    have = _mark_text(mark)
    if not fresh and want == have:
        return False
    print("[run] installing backend packages (a minute on the first start) ...", flush=True)
    if fresh:
        subprocess.run([str(py), "-m", "pip", "install", "-q", "--upgrade", "pip"], check=True)
    # pip's own lines (Collecting, Downloading, Installing) show that it is
    # going; its progress bars only in a terminal, not in a log.
    shown = [] if sys.stdout.isatty() else ["--progress-bar", "off"]
    try:
        subprocess.run([str(py), "-m", "pip", "install", *shown, "-r", str(source)], check=True)
    except subprocess.CalledProcessError:
        if source == ranges:
            raise
        print("[run] requirements.lock did not install here — using requirements.txt", flush=True)
        subprocess.run([str(py), "-m", "pip", "install", *shown, "-r", str(ranges)], check=True)
    mark.write_text(want, encoding="utf-8")
    return True


def prepare(ui: bool = True) -> dict[str, str]:
    """The backend's environment and the UI's packages, made once; the
    variables the backend reads, resolved."""
    install_backend()
    # The UI's packages: installed once, and again when the list of them
    # changed — after a `git pull` that added one, the build would fail.
    modules = ROOT / "frontend" / "node_modules"
    lock = ROOT / "frontend" / "package-lock.json"
    mark = modules / ".sp-lock"
    import hashlib
    want = hashlib.sha256(lock.read_bytes()).hexdigest() if lock.is_file() else ""
    have = _mark_text(mark)
    if ui and (not modules.is_dir() or (want and want != have)):
        print("[run] installing frontend packages ...", flush=True)
        # `npm ci` installs exactly what the lockfile says and never rewrites it.
        verb = "ci" if lock.is_file() else "install"
        subprocess.run([npm(), verb, "--no-audit", "--no-fund"], cwd=ROOT / "frontend", check=True)
        if want:
            mark.write_text(want, encoding="utf-8")

    env = settings()
    # SP_DATA_ROOT > SCAN_DATA_ROOT (former name) > DATA_ROOT > ~/.slightly-parallel
    data = named_data_root(env)
    if not data:
        # The server fills it with the demo data on the first start (backend.db.seed_data_root).
        data = str(_home_data_root())
        if not Path(data).exists():
            print(f"[run] first start: the demo data goes to {data} — set SP_DATA_ROOT in .env to use another folder", flush=True)
    if not (Path(data) / "projects").is_dir():
        print(f"[run] WARN: {Path(data) / 'projects'} does not exist.", flush=True)
        print("[run]       A data root holds the ledgers (tasks.csv, decisions.csv, …) and one folder", flush=True)
        print("[run]       per observed project under projects/<code>/. An empty folder is fine: Setup fills it.", flush=True)
    env["DATA_ROOT"] = data
    # Two malloc arenas, not one per thread: the server's freed memory stayed
    # with each of its ~40 threads. 357 → 294 MB under load, no slower
    # (docs/running.md). glibc only; macOS and Windows ignore it.
    env.setdefault("MALLOC_ARENA_MAX", "2")
    env["HOST"] = env.get("HOST") or DEFAULT_HOST
    env["PORT"] = server_port(env, prefer_port=True)
    env[STOP_TIMEOUT] = str(STOP_TIMEOUT_S)
    return env


def cmd_run(args: list[str]) -> None:
    prod = bool(args) and args[0] in ("--prod", "prod")
    preflight(dev=not prod)
    record_launcher_python()
    build = builds_ui(dev=not prod)
    env = prepare(ui=build)
    backend = [str(venv_python()), "-m", "backend.server"]
    if prod:
        if build:
            print("[run] building frontend ...", flush=True)
            command = [npm(), "run", "build"]
            if not env.get("VERIFY_HUB_SLOT") and env.get("GITHUB_ACTIONS") != "true":
                command = [sys.executable, str(ROOT / "scripts" / "verify.py"), "queue", "--", *command]
            subprocess.run(command, cwd=ROOT / "frontend", check=True, env=env)
        else:
            print("[run] UI: the build in frontend/dist (SP_REBUILD_UI=1 in .env rebuilds it; needs Node 20+)", flush=True)
        print(f"[run] launching Slightly Parallel on http://{url_host(env['HOST'])}:{env['PORT']}", flush=True)
        procs = [spawn(backend, cwd=ROOT / "backend", env=env)]
    else:
        print(f"[run] dev — backend on :{env['PORT']}, Vite on :{env.get('VITE_PORT') or 5173}", flush=True)
        # The backend sends a page request on to the hot-reload UI: its own
        # copy, frontend/dist, is whatever was built last, and two different
        # UIs on two ports read as two servers.
        backend_url = f"http://{url_host(env['HOST'])}:{env['PORT']}"
        proxy_url = f"http://{url_host(_connect_host(env['HOST']))}:{env['PORT']}"
        procs = [
            spawn(backend, cwd=ROOT / "backend", env={**env, "SP_UI_DEV": app_url()}),
            spawn([npm(), "run", "dev"], cwd=ROOT / "frontend", env={"SP_API": proxy_url, **env}),
        ]
        print(f"\n  Backend:  {backend_url}      (docs: /docs, health: /api/health)")
        print(f"  App:      {app_url()}   (dev server with hot reload)\n", flush=True)

    def shutdown(*_: object) -> None:
        # Asked again meanwhile (a second `down`): the stop under way goes on, and no server is asked twice.
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        print("\n[run] shutting down...", flush=True)
        for p in procs:
            stop_tree(p.pid)
        deadline = time.monotonic() + STOP_TIMEOUT_S
        for p in procs:
            try:
                p.wait(timeout=max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                stop_tree(p.pid, force=True)
        # A group outlives its head (vite under npm): make sure it is gone.
        for p in procs:
            stop_tree(p.pid, force=True)
        CHILDREN.unlink(missing_ok=True)
        sys.exit(0)

    # Before the servers are recorded: a recorded server's run, when asked, stops it.
    signal.signal(signal.SIGTERM, shutdown)
    CHILDREN.write_text("\n".join(stamp(p.pid) for p in procs), encoding="utf-8")
    try:
        # One of the pair ending ends the run, so the supervisor restarts both.
        while all(p.poll() is None for p in procs):
            time.sleep(0.5)
    except KeyboardInterrupt:
        shutdown()
    shutdown()


# -------------------------------------------------------------- supervisor


RESTART_MIN = 2          # seconds before a crashed server is started again
RESTART_MAX = 60         # … at most, when it keeps falling over at the start
RESTART_STABLE = 60      # a run that lasted this long was running: the wait starts over
LOG_CAP = 5 * 1024 * 1024    # server.log is cut back to its end past this
LOG_KEEP = 1024 * 1024


def next_delay(delay: int, ran_for: float) -> int:
    """How long to wait before the next start. A server that ran and then
    crashed is started again at once; one that fell over while starting (a
    port taken, a package that will not install) will do so again — each
    wait is twice the last, up to a minute, instead of every two seconds
    for ever."""
    if ran_for >= RESTART_STABLE:
        return RESTART_MIN
    return min(max(delay, RESTART_MIN) * 2, RESTART_MAX)


def trim_log(path: Path | None = None, cap: int = LOG_CAP, keep: int = LOG_KEEP) -> bool:
    """Cut the supervisor's log back to its last `keep` bytes once it is past
    `cap`. In place: the servers hold the file open to append, and go on
    writing at its new end. True when it was cut."""
    path = path or LOG_FILE
    try:
        if path.stat().st_size <= cap:
            return False
        with open(path, "r+b") as f:
            f.seek(-keep, os.SEEK_END)
            tail = f.read()
            tail = tail[tail.find(b"\n") + 1:]   # from the first whole line
            f.seek(0)
            f.truncate()
            f.write(b"[sp] (older lines of this log were dropped)\n" + tail)
        return True
    except (OSError, ValueError):
        return False


def run_options(log) -> dict:
    """How the supervisor starts `sp.py run`: its output into server.log,
    and on Windows no console window of its own (the supervisor has none
    to share, so Windows would open a visible one). The servers it starts
    share that hidden console."""
    kw: dict = {"cwd": ROOT, "stdin": subprocess.DEVNULL, "stdout": log, "stderr": subprocess.STDOUT}
    if WINDOWS:
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return kw


@cache
def _state_lock():
    """The capture lock is standard-library-only and works before the venv exists."""
    source = Path(__file__).resolve().parent / "backend" / "backend" / "hookshared.py"
    return runpy.run_path(str(source))["locked"]


def cmd_supervise(args: list[str]) -> None:
    with ExitStack() as supervisor:
        # The managed child waits for cmd_up to publish its PID before it
        # starts the server. A direct start uses the same handoff lock.
        with _state_lock()(STATE / "startup", timeout_s=None):
            pid = supervisor_pid()
            if pid and pid != os.getpid():
                fail(f"already running (supervisor pid {pid}) — use restart")
            if not supervisor.enter_context(_state_lock()(STATE / "supervisor", timeout_s=0)):
                fail("another supervisor is already running — use restart")
            if not pid:
                PID_FILE.write_text(stamp(os.getpid()), encoding="utf-8")
        _supervise(args[0] if args else "prod")


def _supervise(mode: str) -> None:
    stop_children()
    delay = RESTART_MIN
    # Of this start only: a server that crashes hours later is started with moments of its own.
    moments = {name: os.environ.pop(name) for name in (STOP_AT, LAUNCH_AT) if name in os.environ}
    while True:
        trim_log()
        print(f"[sp] {time.strftime('%F %T')} starting server (mode: {mode})", flush=True)
        run = [sys.executable, str(Path(__file__).resolve()), "run", *(["--prod"] if mode == "prod" else [])]
        began = time.time()
        with open(LOG_FILE, "ab") as log:
            proc = subprocess.Popen(run, env={**os.environ, **moments}, **run_options(log))
        try:
            while True:
                try:
                    proc.wait(timeout=60)
                    break
                except subprocess.TimeoutExpired:
                    trim_log()
        except KeyboardInterrupt:
            return
        ended = time.time()
        stop_children()
        moments = {STOP_AT: str(ended), LAUNCH_AT: str(time.time())}
        ran_for = time.time() - began
        delay = RESTART_MIN if ran_for >= RESTART_STABLE else delay
        print(f"[sp] {time.strftime('%F %T')} server exited — restarting in {delay}s", flush=True)
        time.sleep(delay)
        delay = next_delay(delay, ran_for)


def check_supervised_start() -> None:
    if running():
        fail(f"already running (supervisor pid {supervisor_pid()}) — use restart")
    if STATE.exists():
        with _state_lock()(STATE / "supervisor", timeout_s=0) as available:
            if not available:
                fail("another supervisor is already running — use restart")
    if health():
        fail(f"something already serves {base_url()} outside the supervisor — stop it first")


def cmd_up(args: list[str]) -> None:
    mode = "dev" if args and args[0] in ("--dev", "dev") else "prod"
    os.environ.setdefault(LAUNCH_AT, str(time.time()))      # after a stop: the end of it
    first_start = not STATE.exists()
    if first_start:
        check_supervised_start()
        preflight(dev=mode == "dev")
        STATE.mkdir(exist_ok=True)
    with _state_lock()(STATE / "startup", timeout_s=0) as starting:
        if not starting:
            fail("already starting — wait for the other start to finish")
        check_supervised_start()
        if not first_start:
            preflight(dev=mode == "dev")
        record_launcher_python()
        MODE_FILE.write_text(mode)
        LOG_FILE.write_text("")
        pid = detached([sys.executable, str(Path(__file__).resolve()), "__supervise", mode], LOG_FILE)
        PID_FILE.write_text(stamp(pid), encoding="utf-8")
    for name in (STOP_AT, LAUNCH_AT):       # not for what this command starts next, the window among it
        os.environ.pop(name, None)
    say(f"supervised start (mode: {mode}, supervisor pid {pid})")
    say(f"log: {LOG_FILE.relative_to(ROOT)}")
    # A first start installs the backend's packages and the UI's, and a prod
    # start builds the UI: give it minutes, and stop waiting if it died.
    first = not venv_python().exists() or not (ROOT / "frontend" / "node_modules").is_dir()
    for _ in range(600 if first or mode == "prod" else 120):
        if health():
            say(f"healthy — {base_url()}" + (f" · app: {app_url()}" if mode == "dev" else ""))
            return
        if not alive(pid):
            fail(f"the supervisor stopped — see {LOG_FILE.relative_to(ROOT)}")
        time.sleep(1)
    fail("no healthy response yet — see: sp logs")


def cmd_down(_: list[str] | None = None) -> None:
    pid = supervisor_pid()
    if not pid:
        say("not running (no live supervisor)")
        stop_children()
        PID_FILE.unlink(missing_ok=True)
        return
    asked = time.time()
    # The supervisor leads its own group, and `sp.py run` is in it: the
    # supervisor ends at once, the run stops its servers and waits for them.
    # One deadline for all of it.
    deadline = time.monotonic() + STOP_TIMEOUT_S
    stop_tree(pid)
    if wait_gone([pid], deadline):
        stop_tree(pid, force=True)
    stop_children(deadline, runs_asked=True)
    os.environ.update({STOP_AT: str(asked), LAUNCH_AT: str(time.time())})      # for the `up` of a restart
    PID_FILE.unlink(missing_ok=True)
    say("stopped")


def cmd_restart(_: list[str] | None = None) -> None:
    check_python_prerequisites()
    mode = MODE_FILE.read_text().strip() if MODE_FILE.exists() else "prod"
    cmd_down()
    time.sleep(1)
    cmd_up(["--dev"] if mode == "dev" else [])


def cmd_status(_: list[str] | None = None) -> None:
    if running():
        mode = MODE_FILE.read_text().strip() if MODE_FILE.exists() else "?"
        say(f"supervisor: running (pid {supervisor_pid()}, mode: {mode})")
    else:
        say("supervisor: not running")
    h = health()
    if h:
        try:
            import json
            d = json.loads(h)
            say(f"backend: healthy — projects={d['projects']} agents={d['agents']} data_root={d['data_root']}")
        except (ValueError, KeyError):
            say("backend: healthy")
    else:
        say(f"backend: no response on {base_url()}")
    t = None
    if h:
        try:
            with urllib.request.urlopen(f"{base_url()}/api/terminal/state", timeout=2) as r:
                t = r.read().decode()
        except OSError:
            t = None
    if t:
        try:
            import json
            d = json.loads(t)
            say(f"terminal: {'on' if d.get('enabled') else 'off'}{' (forced by .env)' if d.get('forced') else ''}"
                f"{' · tmux' if d.get('tmux') else ''}")
        except ValueError:
            pass
    # For scripts and CI: status fails when nothing answers.
    if not h:
        sys.exit(1)


def cmd_logs(_: list[str] | None = None) -> None:
    """The server's own log (every request) and the supervisor's beside it, followed."""
    files = [f for f in (APP_LOG, LOG_FILE) if f.exists()]
    if not files:
        fail("no log yet — start it with: sp up")
    with ExitStack() as stack:
        handles = []
        for f in files:
            h = stack.enter_context(open(f, encoding="utf-8", errors="replace"))
            print(f"==> {f.relative_to(ROOT)} <==")
            print("\n".join(line.rstrip("\n") for line in deque(h, maxlen=50)), flush=True)
            handles.append(h)
        try:
            while True:
                for h in handles:
                    chunk = h.read()
                    if chunk:
                        print(chunk, end="", flush=True)
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass


def operator_cookie() -> str:
    """The cookie the server hands its own pages (server.OperatorCookie). A
    setting is the operator's write, and this command is the operator."""
    import urllib.request
    req = urllib.request.Request(f"{base_url()}/api/health", headers={"Sec-Fetch-Site": "same-origin"})
    with urllib.request.urlopen(req, timeout=5) as r:
        got = r.headers.get("Set-Cookie", "")
    return got.split(";", 1)[0]


def cmd_terminal(args: list[str]) -> None:
    """The terminal is a setting now (terminal.enabled): no token to paste.

    `on` / `off` set it through the running server; the drawer's switch and
    Settings › Terminal do the same. SP_ENABLE_TERMINAL in .env still
    forces it on, for whoever set it that way.
    """
    what = args[0] if args else "status"
    if what in ("on", "off"):
        if not running():
            fail("start Slightly Parallel first (sp up), or switch it in Settings › Terminal")
        import json
        import urllib.request
        body = json.dumps({"values": {"terminal.enabled": what == "on"}}).encode()
        req = urllib.request.Request(f"{base_url()}/api/settings", data=body, method="POST",
                                     headers={"Content-Type": "application/json",
                                              "Cookie": operator_cookie()})
        with urllib.request.urlopen(req, timeout=5) as response:
            response.read()
        say(f"terminal {what} — the ` key opens it on any page")
        if what == "off" and settings().get("SP_ENABLE_TERMINAL") == "1":
            say("note: SP_ENABLE_TERMINAL=1 in .env still forces it on; remove it to switch off")
    else:
        cmd_status()


def _program_call(method: str, path: str, body: dict | None = None) -> dict:
    """One call of the operator's /api/programs on the running server."""
    import json
    if not health():
        fail("start Slightly Parallel first (sp up), or use Settings › Programs")
    data = json.dumps(body or {}).encode() if method == "POST" else None
    req = urllib.request.Request(f"{base_url()}{path}", data=data, method=method,
                                 headers={"Content-Type": "application/json", "Cookie": operator_cookie()})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read().decode("utf-8")).get("detail") or exc.reason
        except Exception:  # noqa: BLE001 — the status is the answer then
            detail = exc.reason
        fail(str(detail))


def cmd_program(args: list[str]) -> None:
    """Programs as participants (backend/programs.py): `add NAME --about
    "…"` connects one and prints its key once, the key file and the MCP
    config to put into the program; `list`; `revoke NAME`."""
    import json
    from urllib.parse import quote
    word = args[0] if args else "list"
    if word == "add":
        rest = args[1:]
        about = ""
        if "--about" in rest:
            at = rest.index("--about")
            about = " ".join(rest[at + 1:at + 2])
            rest = rest[:at] + rest[at + 2:]
        if len(rest) != 1:
            fail('usage: sp program add NAME --about "one line"')
        made = _program_call("POST", "/api/programs", {"name": rest[0], "about": about})
        say(f"program {made['id']} connected")
        print(f"  key (shown once): {made['key']}")
        print(f"  key file (only you can read it): {made['key_file']}")
        print("  MCP config for the program:")
        print(json.dumps(made["config"], indent=2, ensure_ascii=False))
    elif word == "list":
        got = _program_call("GET", "/api/programs")["programs"]
        if not got:
            say("no programs: sp program add NAME --about \"one line\"")
        for p in got:
            state = f"revoked {p['revoked_at']}" if p["revoked_at"] else "connected"
            last = f"last call {p['last_action_at']} ({p['last_action']})" if p["last_action_at"] else "no call yet"
            print(f"  {p['id']:<24} {state:<30} {last}  {p['about']}")
    elif word == "revoke" and len(args) == 2:
        got = _program_call("POST", f"/api/programs/{quote(args[1], safe='')}/revoke", {})
        say(f"program {got['id']} revoked at {got['revoked_at']}: its next call is refused")
    else:
        fail('usage: sp program add NAME --about "one line" | list | revoke NAME')


def autostart_module():
    """backend/backend/autostart.py, by path: standard library only, and the
    backend's own environment may not exist yet."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("sp_autostart", ROOT / "backend" / "backend" / "autostart.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def cmd_check(_: list[str] | None = None) -> None:
    """The #sp checks (backend/checkup.py) for the folder this runs in. With
    the server down, what can be seen from outside it: the supervisor, the
    port, the data folder, the disk, and the end of the supervisor's log."""
    import json
    from urllib.parse import urlencode
    marks = {"ok": "ok  ", "note": "note", "concern": "!!  ", "unknown": "??  "}
    try:
        with urllib.request.urlopen(f"{base_url()}/api/checkup?{urlencode({'cwd': os.getcwd()})}", timeout=60) as r:
            result = json.loads(r.read().decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001 — not running or not answering: look from outside
        result = None
    if result:
        say(result["verdict"])
        for f in result["findings"]:
            print(f"  {marks.get(f['status'], '    ')} {f['title']}" + (f" — {f['evidence']}" if f["evidence"] else ""))
            if f["next"] and f["status"] != "ok":
                print(f"       → {f['next']}")
        sys.exit(1 if result["counts"].get("concern") else 0)
    say(f"the server does not answer on {base_url()}")
    env = settings()
    data = Path(named_data_root(env) or str(_home_data_root()))
    host, port = base_url().split("//", 1)[1].rsplit(":", 1)
    print(f"  {'ok  ' if running() else '!!  '} supervisor: {'running' if running() else 'not running'}"
          + ("" if running() else "  → python sp.py up"))
    if not port_free(host, int(port)):
        print(f"  !!   port {port} is taken by another program, or the server is stuck starting")
    print(f"  {'ok  ' if data.is_dir() else '!!  '} data folder: {data}" + ("" if data.is_dir() else " (missing)"))
    try:
        free = shutil.disk_usage(data if data.is_dir() else ROOT).free
        print(f"  {'ok  ' if free > 2 * 1024**3 else '!!  '} disk: {free / 1024**3:.1f} GB free")
    except OSError:
        pass
    tail = LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()[-12:] if LOG_FILE.is_file() else []
    if tail:
        print("  the supervisor's log ends with:")
        for line in tail:
            print(f"    {line}")
    say("then: python sp.py up, or python sp.py report to send")
    sys.exit(1)


def cmd_report(_: list[str] | None = None) -> None:
    """One file to send when something is wrong (backend/diagnostics.py):
    from the running server when it answers, else from the files alone."""
    name = time.strftime("slightly-parallel-report-%y%m%d-%H%M%S.md")
    out = ROOT / name
    text = ""
    try:
        with urllib.request.urlopen(f"{base_url()}/api/diagnostics/report", timeout=60) as r:
            text = r.read().decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 — not running, or not answering: build it here
        pass
    if not text:
        import importlib.util
        spec = importlib.util.spec_from_file_location("sp_diagnostics", ROOT / "backend" / "backend" / "diagnostics.py")
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        env = settings()
        data = named_data_root(env) or str(_home_data_root())
        text = mod.report(app_root=ROOT, data_root=Path(data), log_file=APP_LOG, supervisor_file=LOG_FILE)
    out.write_text(text, encoding="utf-8")
    say(f"report: {out}")
    say("no chat text and no .env values in it; read it, then send it with a line on what went wrong")


def cmd_open(_: list[str] | None = None) -> None:
    """The shortcut's command: start it when it is not up, then open it."""
    import webbrowser
    if health():
        record_launcher_python()
    else:
        cmd_up([])
    dev = running() and MODE_FILE.exists() and MODE_FILE.read_text().strip() == "dev"
    url = app_url() if dev else base_url()
    say(f"opening {url}")
    webbrowser.open(url)


WINDOW_ENTRY = "slightly-parallel-terminal.desktop"
DESKTOP = ROOT / "desktop"


def window_entry(python: str) -> str:
    """The menu entry (Linux): starts the server when it is down, then the window."""
    exec_line = autostart_module().desktop_exec(python, ROOT / "sp.py", "window")
    return ("[Desktop Entry]\nType=Application\nName=Slightly Parallel Terminal\n"
            "Comment=The terminal of Slightly Parallel in a window of its own\n"
            f"Exec={exec_line}\nIcon=utilities-terminal\nTerminal=false\n"
            "Categories=Development;TerminalEmulator;\nStartupWMClass=slightly-parallel-terminal\n")


def electron_bin() -> Path:
    """Electron's own program, not npm's `electron` launcher: that one is a
    Node script, and a start from the applications menu has no Node on its
    PATH when Node came from nvm."""
    dist = DESKTOP / "node_modules" / "electron" / "dist"
    try:
        name = (DESKTOP / "node_modules" / "electron" / "path.txt").read_text(encoding="utf-8").strip()
    except OSError:
        name = "electron.exe" if WINDOWS else "electron"
    return dist / name


def sandbox_usable(dist: Path) -> bool:
    """Whether Chromium's sandbox can start on this Linux. Ubuntu 24.04 and
    later forbid the user namespaces it uses to programs without an AppArmor
    profile; then it needs its helper owned by root with the setuid bit,
    which only an administrator can set."""
    if not sys.platform.startswith("linux"):
        return True
    try:
        restricted = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns").read_text().strip() == "1"
    except OSError:
        restricted = False
    if not restricted:
        return True
    helper = dist / "chrome-sandbox"
    try:
        st = helper.stat()
    except OSError:
        return False
    return st.st_uid == 0 and bool(st.st_mode & 0o4000)


def window_origin() -> str:
    """Select Vite only when the backend redirects to our configured dev UI."""
    class WithoutRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    backend, dev = base_url(), app_url()
    try:
        with urllib.request.build_opener(WithoutRedirect()).open(f"{backend}/term", timeout=2):
            pass
    except urllib.error.HTTPError as error:
        with error:
            if error.code == 307 and error.headers.get("Location") == f"{dev}/term":
                return dev
    except (OSError, ValueError):
        pass
    return backend


def cmd_window(args: list[str]) -> None:
    """The terminal in a window of its own (desktop/, Electron)."""
    word = args[0] if args else ""
    if word in ("menu", "off"):
        if WINDOWS or sys.platform == "darwin":
            fail("the menu entry is written for Linux so far; start the window with: sp window")
        entry = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "applications" / WINDOW_ENTRY
        record_launcher_python()
        if word == "menu":
            entry.parent.mkdir(parents=True, exist_ok=True)
            entry.write_text(window_entry(sys.executable), encoding="utf-8")
            say(f"window: {entry} — “Slightly Parallel Terminal” is in the applications menu")
        else:
            gone = entry.exists()
            entry.unlink(missing_ok=True)
            say("window: removed from the applications menu" if gone else "window: it was not in the menu")
        return
    if not electron_bin().exists():
        if not health():
            # Admit the server startup before doing a potentially long install.
            check_supervised_start()
            preflight(dev=False)
        npm = shutil.which("npm")
        if not npm:
            fail("the window needs Node 20+ with npm to install Electron once (https://nodejs.org)")
        say("window: installing Electron into desktop/ (about 100 MB, once)…")
        if subprocess.run([npm, "install", "--no-audit", "--no-fund"], cwd=DESKTOP).returncode != 0:
            fail("npm install in desktop/ failed: run it there by hand to see why")
    if health():
        record_launcher_python()
    else:
        cmd_up([])
    import json
    import urllib.request
    try:
        req = urllib.request.Request(f"{base_url()}/api/terminal/state", headers={"Cookie": operator_cookie()})
        state = json.loads(urllib.request.urlopen(req, timeout=5).read())
    except Exception:  # noqa: BLE001 — the window itself says what is wrong
        state = {}
    if state and not state.get("enabled"):
        say("the terminal is switched off: sp terminal on (the window opens, and says the same)")
    extra: list[str] = []
    dist = DESKTOP / "node_modules" / "electron" / "dist"
    if not sandbox_usable(dist):
        # The window shows only this computer's own server and refuses to
        # navigate anywhere else, so it runs without Chromium's sandbox
        # rather than not at all.
        extra.append("--no-sandbox")
        say("window: this Linux does not let Chromium's sandbox start without an administrator; running without it.")
        say(f"        to switch it on: sudo chown root '{dist / 'chrome-sandbox'}' && sudo chmod 4755 '{dist / 'chrome-sandbox'}'")
    pid = detached([str(electron_bin()), str(DESKTOP), *extra, f"--url={window_origin()}", *args], STATE / "window.log")
    say(f"window: started (pid {pid}); its log is {STATE / 'window.log'}")


def _switch(kind: str, args: list[str], what_on: str) -> None:
    auto = autostart_module()
    word = args[0] if args else ("on" if kind == "shortcut" else "status")
    try:
        if word == "on":
            for path in auto.enable(ROOT, kind, python=sys.executable):
                say(f"{kind}: {path}")
            say(what_on)
        elif word == "off":
            gone = auto.disable(ROOT, kind)
            say(f"{kind} off" + (f" — removed {', '.join(gone)}" if gone else " — nothing was there"))
        else:
            st = auto.status(ROOT)[kind]
            say(f"{kind}: {'on — ' + ', '.join(st['paths']) if st['on'] else 'off'}")
    except auto.RecordUnreadable as exc:
        fail(str(exc))


def cmd_autostart(args: list[str]) -> None:
    _switch("autostart", args, "the server starts when you log in (sp autostart off to stop)")


def cmd_shortcut(args: list[str]) -> None:
    _switch("shortcut", args, "the shortcut opens the app, and starts the server first when it is not running")


def cmd_export(args: list[str]) -> None:
    """Stream the complete message ledger in importable CSV format."""
    if args != ["messages"]:
        fail("usage: sp.py export messages")
    import csv
    sys.path.insert(0, str(ROOT / "backend"))
    from backend import messagedb
    root = Path(named_data_root(settings()) or _home_data_root())
    configure = getattr(sys.stdout, "reconfigure", None)
    if configure:
        configure(encoding="utf-8", newline="")
    with messagedb.connection(root) as db:
        writer = csv.writer(sys.stdout, lineterminator="\n")
        writer.writerow(messagedb.FIELDS)
        writer.writerows(db.execute(f"SELECT {messagedb.FIELD_LIST} FROM messages ORDER BY rowid"))


COMMANDS = {
    "export": cmd_export,
    "run": cmd_run, "up": cmd_up, "down": cmd_down, "restart": cmd_restart, "status": cmd_status,
    "logs": cmd_logs, "terminal": cmd_terminal, "open": cmd_open, "autostart": cmd_autostart,
    "shortcut": cmd_shortcut, "window": cmd_window, "report": cmd_report, "check": cmd_check,
    "program": cmd_program, "__supervise": cmd_supervise,
}


def record_launcher_python() -> None:
    STATE.mkdir(exist_ok=True)
    # The interpreter this ran with: the server's Setup switches write it
    # into the autostart entry and the shortcut (backend/autostart.py).
    try:
        (STATE / "python").write_text(sys.executable, encoding="utf-8")
    except OSError:
        pass


def main(argv: list[str]) -> None:
    # Server-start commands record the interpreter only after admission.
    if not argv or argv[0] not in ("run", "up", "restart", "open", "window", "export"):
        record_launcher_python()
    if not argv or argv[0] not in COMMANDS:
        print(__doc__.split("\n\n")[1])
        sys.exit(1)
    COMMANDS[argv[0]](argv[1:])


if __name__ == "__main__":
    main(sys.argv[1:])
