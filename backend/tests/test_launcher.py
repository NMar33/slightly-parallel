"""The launcher (sp.py) reads .env the way bash's `source` read it."""

from __future__ import annotations

import importlib.util
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

LAUNCHER = Path(__file__).resolve().parents[2] / "sp.py"


@pytest.fixture()
def launcher(sp_py, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(sp_py, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(sp_py, "STATE", tmp_path)
    return sp_py


def test_env_lines_read_as_bash_read_them(launcher, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME_DIR", "/home/x")
    launcher.ENV_FILE.write_text(
        '# a comment\n'
        'SCAN_DATA_ROOT="/data/with space"\n'
        "export HOST=0.0.0.0\n"
        "SP_PORT=9000  # the port\n"
        "LITERAL='$HOME_DIR/raw'\n"
        'EXPANDED="$HOME_DIR/data"\n'
        "not a line\n", encoding="utf-8")
    env = launcher.read_env()
    assert env == {"SCAN_DATA_ROOT": "/data/with space", "HOST": "0.0.0.0", "SP_PORT": "9000",
                   "LITERAL": "$HOME_DIR/raw", "EXPANDED": "/home/x/data"}
    assert launcher.base_url() == "http://0.0.0.0:9000"


def test_env_set_replaces_one_line_and_keeps_the_rest(launcher) -> None:
    launcher.ENV_FILE.write_text('A="1"\nSP_ENABLE_TERMINAL="0"\nB="2"\n', encoding="utf-8")
    launcher.env_set("SP_ENABLE_TERMINAL", "1")
    assert launcher.read_env() == {"A": "1", "B": "2", "SP_ENABLE_TERMINAL": "1"}


def test_two_env_writers_at_once_never_take_each_others_temp_file(launcher, monkeypatch) -> None:
    """env.tmp was one name for every writer: the second os.replace found the
    first one's file moved, or moved a file still being written (round 5)."""
    import threading
    launcher.ENV_FILE.write_text('A="1"\n', encoding="utf-8")
    real_write = Path.write_text
    gate = threading.Barrier(2)

    def write_text(self, *a, **k):
        out = real_write(self, *a, **k)
        if self.name.endswith(".tmp"):
            gate.wait(timeout=5)   # both temp files written before either replace
        return out
    monkeypatch.setattr(Path, "write_text", write_text)
    errors: list[BaseException] = []

    def run(key: str) -> None:
        try:
            launcher.env_set(key, "1")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
    threads = [threading.Thread(target=run, args=(k,)) for k in ("B", "C")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, errors
    assert not list(launcher.STATE.glob("*.tmp"))
    assert launcher.read_env()["A"] == "1"


def test_the_venv_python_is_where_each_system_puts_it(launcher, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(launcher, "WINDOWS", True)
    assert launcher.venv_python().parts[-2:] == ("Scripts", "python.exe")
    monkeypatch.setattr(launcher, "WINDOWS", False)
    assert launcher.venv_python().parts[-2:] == ("bin", "python")


# ---------------------------------------------------------------------------
# A pid in a state file is a process only together with when it started
# ---------------------------------------------------------------------------


@pytest.fixture()
def state(launcher, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The launcher with its state files in a temp folder — never the real ones."""
    monkeypatch.setattr(launcher, "PID_FILE", tmp_path / "supervisor.pid")
    monkeypatch.setattr(launcher, "CHILDREN", tmp_path / "children")
    monkeypatch.setattr(launcher, "LOG_FILE", tmp_path / "server.log")
    return launcher


@pytest.fixture()
def stranger():
    """A process that is not Slightly Parallel's, leading a group of its own."""
    import subprocess
    import sys
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    yield proc
    proc.kill()
    proc.wait()


@pytest.mark.skipif(not Path("/proc").is_dir(), reason="reads /proc")
def test_a_stale_children_file_stops_nobody_elses_process(state, stranger) -> None:
    """After a power cut the file is still there and the numbers are someone
    else's: the next start must not stop that process and its group."""
    import time
    # Recorded with another start time: the number was handed out again.
    state.CHILDREN.write_text(f"{stranger.pid} 12345\n", encoding="utf-8")
    state.stop_children()
    time.sleep(0.2)
    assert stranger.poll() is None
    assert not state.CHILDREN.exists()          # the stale file is gone
    # A file from before starts were recorded: judged by what the process runs.
    state.CHILDREN.write_text(f"{stranger.pid}\n", encoding="utf-8")
    state.stop_children()
    time.sleep(0.2)
    assert stranger.poll() is None
    # The process this file did record is stopped, as before.
    state.CHILDREN.write_text(state.stamp(stranger.pid) + "\n", encoding="utf-8")
    state.stop_children()
    assert stranger.wait(timeout=5) is not None


@pytest.mark.skipif(not Path("/proc").is_dir(), reason="reads /proc")
def test_a_stale_supervisor_pid_is_not_a_running_supervisor(state, stranger) -> None:
    state.PID_FILE.write_text(f"{stranger.pid} 12345", encoding="utf-8")
    assert state.supervisor_pid() == 0 and not state.running()
    assert not state.PID_FILE.exists()
    state.cmd_down()                             # "not running": and nobody was signalled
    assert stranger.poll() is None
    state.PID_FILE.write_text(state.stamp(stranger.pid), encoding="utf-8")
    assert state.supervisor_pid() == stranger.pid and state.running()


def test_a_pid_file_from_before_is_judged_by_its_command(state, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(state, "alive", lambda pid: True)
    monkeypatch.setattr(state, "command_of", lambda pid: {
        7: "/repo/backend/.venv/bin/python -m backend.server", 8: "npm run dev",
        9: "python3 /repo/sp.py __supervise dev", 10: "/usr/bin/gnome-shell"}[pid])
    assert [state.ours(pid, "") for pid in (7, 8, 9, 10)] == [True, True, True, False]


def test_two_up_commands_start_only_one_supervisor(tmp_path: Path) -> None:
    import subprocess
    import sys
    import time

    shim = tmp_path / "launch.py"
    shim.write_text('''
import importlib.util
import os
import sys
import time
from pathlib import Path

spec = importlib.util.spec_from_file_location("launcher", sys.argv[1])
sp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sp)
sp.ROOT = sp.STATE = Path(__file__).parent
sp.LOG_FILE = sp.STATE / "server.log"
sp.MODE_FILE = sp.STATE / "mode"
sp.PID_FILE = sp.STATE / "supervisor.pid"
entered, release = (sp.STATE / name for name in ("entered", "release"))
started = sp.STATE / "started"
sp.running = lambda: sp.PID_FILE.exists()
sp.health = started.exists
sp.stamp = str

def preflight(**kwargs):
    if sys.argv[2] == "first":
        entered.touch()
        deadline = time.monotonic() + 20
        while not release.exists() and time.monotonic() < deadline:
            time.sleep(0.01)

def detached(args, log):
    with started.open("a", encoding="utf-8") as out:
        out.write(f"{os.getpid()}\\n")
    return os.getpid()

sp.preflight = preflight
sp.detached = detached
sp.cmd_up([])
''', encoding="utf-8")
    command = [sys.executable, str(shim), str(LAUNCHER)]
    with subprocess.Popen([*command, "first"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as first:
        try:
            deadline = time.monotonic() + 15
            while not (tmp_path / "entered").exists() and first.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            assert (tmp_path / "entered").exists()
            second = subprocess.run([*command, "second"], capture_output=True, text=True, timeout=10)
        finally:
            (tmp_path / "release").touch()
        out, err = first.communicate(timeout=10)
    assert first.returncode == 0, (out, err)
    assert second.returncode == 1 and "already starting" in second.stderr, (second.stdout, second.stderr)
    [pid] = (tmp_path / "started").read_text().splitlines()
    assert (tmp_path / "supervisor.pid").read_text() == pid


def test_a_second_supervisor_does_not_touch_children(state, monkeypatch) -> None:
    from backend.hookshared import locked

    def stop_children():
        pytest.fail("a second supervisor tried to stop children")

    monkeypatch.setattr(state, "stop_children", stop_children)
    with locked(state.STATE / "supervisor", timeout_s=0) as held:
        assert held
        with pytest.raises(SystemExit) as refused:
            state.cmd_supervise([])
    assert refused.value.code == 1


# ---------------------------------------------------------------------------
# The backend's packages are installed when their list changed, not at every start
# ---------------------------------------------------------------------------


@pytest.fixture()
def repo(state, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A repository of its own for the launcher, with pip only recorded."""
    root = tmp_path / "repo"
    (root / "backend" / ".venv" / "bin").mkdir(parents=True)
    (root / "backend" / ".venv" / "bin" / "python").write_text("", encoding="utf-8")
    (root / "backend" / "requirements.txt").write_text("fastapi>=0.1\n", encoding="utf-8")
    monkeypatch.setattr(state, "ROOT", root)
    monkeypatch.setattr(state, "WINDOWS", False)
    calls: list[list[str]] = []
    fail: list[str] = []

    def run(argv, **kw):
        import subprocess
        calls.append([str(a) for a in argv])
        if any(name in calls[-1][-1] for name in fail):
            raise subprocess.CalledProcessError(1, argv)

    monkeypatch.setattr(state.subprocess, "run", run)
    return state, root, calls, fail


def test_pip_runs_once_and_again_when_the_list_changed(repo) -> None:
    launcher, root, calls, _ = repo
    assert launcher.install_backend() is True            # no stamp yet: installed
    assert calls[-1][-2:] == ["-r", str(root / "backend" / "requirements.txt")]
    calls.clear()
    assert launcher.install_backend() is False and calls == []     # every later start: nothing
    (root / "backend" / "requirements.txt").write_text("fastapi>=0.2\n", encoding="utf-8")
    assert launcher.install_backend() is True and len(calls) == 1  # the list changed


def test_the_lock_is_installed_when_there_is_one(repo) -> None:
    launcher, root, calls, fail = repo
    lock = root / "backend" / "requirements.lock"
    lock.write_text("fastapi==0.1.0\n", encoding="utf-8")
    assert launcher.install_backend() is True
    assert calls[-1][-1] == str(lock)
    # A lock that does not install on this system: the ranges it came from.
    lock.write_text("fastapi==0.1.1\n", encoding="utf-8")
    fail.append("requirements.lock")
    calls.clear()
    assert launcher.install_backend() is True
    assert [c[-1] for c in calls] == [str(lock), str(root / "backend" / "requirements.txt")]
    calls.clear()
    assert launcher.install_backend() is False


# ---------------------------------------------------------------------------
# A server that keeps falling over is not restarted every two seconds for ever
# ---------------------------------------------------------------------------


def test_the_wait_before_a_restart_grows_and_starts_over(launcher) -> None:
    delay, waits = launcher.RESTART_MIN, []
    for _ in range(8):                           # fell over at the start, eight times
        waits.append(delay)
        delay = launcher.next_delay(delay, ran_for=1.0)
    assert waits == [2, 4, 8, 16, 32, 60, 60, 60]
    assert launcher.next_delay(60, ran_for=3600.0) == launcher.RESTART_MIN   # it ran: a crash, not a fault


def test_the_supervisors_log_is_cut_back_to_its_end(state) -> None:
    log = state.LOG_FILE
    log.write_bytes(b"".join(b"line %06d\n" % i for i in range(20_000)))
    assert state.trim_log(cap=10**9) is False                 # under the cap: untouched
    with open(log, "ab") as writer:                           # a server holding it open
        assert state.trim_log(cap=100_000, keep=10_000) is True
        writer.write(b"written after the cut\n")
    lines = log.read_bytes().splitlines()
    assert len(log.read_bytes()) < 11_000
    assert lines[0].startswith(b"[sp]") and lines[1].startswith(b"line ")
    assert lines[-2] == b"line 019999" and lines[-1] == b"written after the cut"


def test_a_server_the_launcher_starts_never_reads_the_keyboard(launcher, monkeypatch: pytest.MonkeyPatch) -> None:
    """Vite reads stdin for its shortcuts; in its own process group that read
    stops it dead (SIGTTIN), and the page never answers."""
    import subprocess
    seen: dict = {}

    class Fake:
        pid = 1

    def popen(args, **kw):
        seen.update(kw)
        return Fake()

    monkeypatch.setattr(launcher.subprocess, "Popen", popen)
    launcher.spawn(["vite"], cwd="/tmp")
    assert seen["stdin"] is subprocess.DEVNULL


def test_the_supervisor_starts_the_run_into_the_log_without_a_window(launcher, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import subprocess
    with open(tmp_path / "server.log", "ab") as log:
        kw = launcher.run_options(log)
        assert kw["stdout"] is log and kw["stderr"] is subprocess.STDOUT and kw["stdin"] is subprocess.DEVNULL
        assert ("creationflags" in kw) is launcher.WINDOWS   # Windows: no console window; elsewhere nothing
        monkeypatch.setattr(launcher, "WINDOWS", True)
        assert launcher.run_options(log)["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


def test_a_production_start_needs_node_only_without_the_shipped_ui(launcher, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    """A release ships frontend/dist: a production start with no Node serves
    it; the hot-reload start, or a tree without the build, still asks for Node."""
    monkeypatch.setattr(launcher.shutil, "which", lambda name: None)
    monkeypatch.setattr(launcher, "settings", lambda: {})
    monkeypatch.setattr(launcher, "port_free", lambda host, port: True)
    monkeypatch.setattr(launcher, "venv_python", lambda: Path("/nowhere/python"))
    monkeypatch.setattr(launcher, "prebuilt_ui", lambda: True)
    launcher.preflight(dev=False)                       # no fail: the shipped UI is served
    assert launcher.builds_ui(dev=False) is False
    assert launcher.builds_ui(dev=True) is True
    with pytest.raises(SystemExit):
        launcher.preflight(dev=True)
    assert "Node 20+" in capsys.readouterr().err
    monkeypatch.setattr(launcher, "prebuilt_ui", lambda: False)
    with pytest.raises(SystemExit):
        launcher.preflight(dev=False)
    assert "Node 20+" in capsys.readouterr().err
    assert launcher.builds_ui(dev=False) is True


def test_a_port_someone_listens_on_is_busy(launcher) -> None:
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.bind(("127.0.0.1", 0))
        # Nobody accepts here: port_free connects once per call, and macOS
        # refuses the second connection when the backlog is one.
        srv.listen(5)
        port = srv.getsockname()[1]
        assert launcher.port_free("127.0.0.1", port) is False
        assert launcher.port_free("0.0.0.0", port) is False
    assert launcher.port_free("127.0.0.1", port) is True


def test_a_listener_a_bind_misses_is_still_found_by_connecting(launcher, monkeypatch: pytest.MonkeyPatch) -> None:
    """macOS lets a 127.0.0.1 bind share a port with a 0.0.0.0 listener, and
    Windows with SO_REUSEADDR lets a bind succeed on a busy port: the bind
    alone says free."""
    import socket

    class Sock:
        def __init__(self, *_a):
            self.opts: list = []
        def __enter__(self):
            return self
        def __exit__(self, *_a):
            return False
        def settimeout(self, _t):
            pass
        def connect_ex(self, _addr):
            return 0                       # someone answers
        def setsockopt(self, *a):
            self.opts.append(a)
        def bind(self, _addr):
            pass                           # the bind "succeeds"

    monkeypatch.setattr(socket, "socket", Sock)
    assert launcher.port_free("127.0.0.1", 8131) is False


def test_on_windows_the_port_check_does_not_reuse_addresses(launcher, monkeypatch: pytest.MonkeyPatch) -> None:
    import socket
    made: list = []

    class Sock:
        def __init__(self, *_a):
            self.opts: list = []
            made.append(self)
        def __enter__(self):
            return self
        def __exit__(self, *_a):
            return False
        def settimeout(self, _t):
            pass
        def connect_ex(self, _addr):
            return 111                     # refused: nobody listens
        def setsockopt(self, _level, opt, _v):
            self.opts.append(opt)
        def bind(self, _addr):
            pass

    monkeypatch.setattr(socket, "socket", Sock)
    monkeypatch.setattr(socket, "SO_EXCLUSIVEADDRUSE", -5, raising=False)
    monkeypatch.setattr(launcher, "WINDOWS", True)
    assert launcher.port_free("127.0.0.1", 8131) is True
    assert all(socket.SO_REUSEADDR not in s.opts for s in made)
    assert any(-5 in s.opts for s in made)


def test_preflight_refuses_a_python_without_the_tar_safety_filter(launcher, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    import tarfile
    monkeypatch.delattr(tarfile, "data_filter")
    with pytest.raises(SystemExit):
        launcher.preflight(dev=False)
    assert "Python 3.11.4+ is needed" in capsys.readouterr().err


def test_sp_sh_prefers_a_named_newer_python(tmp_path: Path) -> None:
    import os
    import shutil
    if os.name == "nt":
        pytest.skip("sp.sh is the POSIX launcher; Windows has sp.py")
    import subprocess
    root = Path(__file__).resolve().parents[2]
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    for name in ("python3", "python3.12"):
        stub = bin_ / name
        stub.write_text(f"#!/bin/sh\necho {name}\n")
        stub.chmod(0o755)
    (bin_ / "dirname").symlink_to(shutil.which("dirname"))
    shutil.copy(root / "sp.sh", tmp_path / "sp.sh")
    got = subprocess.run(["/bin/bash", str(tmp_path / "sp.sh")], env={"PATH": str(bin_)},
                         capture_output=True, text=True, timeout=10)
    assert got.stdout.strip() == "python3.12"


def test_sp_cmd_checks_that_python_runs_before_handing_over() -> None:
    """The Microsoft Store alias named `python` exists but runs nothing."""
    text = (Path(__file__).resolve().parents[2] / "sp.cmd").read_text(encoding="utf-8")
    line = next(ln for ln in text.splitlines() if "goto :python" in ln)
    assert line.index('python -c "import sys"') < line.index("goto :python")


def test_sp_cmd_ends_with_sp_py_s_own_exit_code() -> None:
    """`cmd /c sp.cmd status` returned 0 with nothing running: a script
    could not tell. Each handover ends the batch with sp.py's code."""
    lines = (Path(__file__).resolve().parents[2] / "sp.cmd").read_text(encoding="utf-8").splitlines()
    runs = [i for i, ln in enumerate(lines) if ln.strip().endswith("sp.py %*")]
    # py with a supported version (in the loop), plain py -3, python.
    assert len(runs) == 3 and all(lines[i + 1].strip() in ("exit /b %errorlevel%", "exit /b !errorlevel!") for i in runs)
    assert "EnableDelayedExpansion" in "\n".join(lines)          # !errorlevel! is read inside the loop


def test_the_hot_reload_start_sends_pages_to_the_vite_port(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """sp.py with no --prod names the Vite UI in SP_UI_DEV: a page asked of
    the backend's port goes there with its path and query; the API stays."""
    from fastapi.testclient import TestClient
    from backend.server import create_app
    monkeypatch.setenv("SP_UI_DEV", "http://127.0.0.1:5181/")
    with TestClient(create_app(data_root=tmp_path / "data", watch=False)) as c:
        r = c.get("/project/alpha?tab=sprints", follow_redirects=False)
        assert r.status_code == 307 and r.headers["location"] == "http://127.0.0.1:5181/project/alpha?tab=sprints"
        r = c.get("/", follow_redirects=False)
        assert r.status_code == 307 and r.headers["location"] == "http://127.0.0.1:5181/"
        assert c.get("/api/nothing-here").status_code == 404
        assert c.get("/api/health").status_code == 200


def test_an_e2e_run_points_the_server_at_a_build_of_its_own(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A `vite build` in the checkout rewrote frontend/dist under a running
    e2e suite. SP_FRONTEND_DIST names another folder, served instead; unset,
    the checkout's frontend/dist as before; a folder that is not there is
    named, as a missing frontend/dist is."""
    from fastapi.testclient import TestClient
    from backend import server
    from backend.server import create_app
    for dist, word in ((tmp_path / "checkout" / "frontend" / "dist", "checkout"), (tmp_path / "run-dist", "own")):
        (dist / "assets").mkdir(parents=True)
        (dist / "index.html").write_text(f"<title>{word}</title>", encoding="utf-8")
        (dist / "assets" / "a.js").write_text(word, encoding="utf-8")
    (tmp_path / "data").mkdir()
    monkeypatch.setattr(server, "_REPO_ROOT", tmp_path / "checkout")

    def pages() -> tuple[str, str, str]:
        with TestClient(create_app(data_root=tmp_path / "data", watch=False)) as c:
            assert c.get("/api/nothing-here").status_code == 404
            return c.get("/").text, c.get("/project/alpha").text, c.get("/assets/a.js").text

    monkeypatch.setenv("SP_FRONTEND_DIST", str(tmp_path / "run-dist"))
    page, deep, asset = pages()
    assert "own" in page and "own" in deep and asset == "own"
    monkeypatch.delenv("SP_FRONTEND_DIST")
    page, deep, asset = pages()
    assert "checkout" in page and "checkout" in deep and asset == "checkout"
    monkeypatch.setenv("SP_FRONTEND_DIST", str(tmp_path / "not-built"))
    page, _, _ = pages()
    assert "frontend build not present" in page and "not-built" in page


def test_the_environment_is_made_with_a_python_the_packages_are_built_for(launcher, monkeypatch: pytest.MonkeyPatch) -> None:
    """A Windows runner whose newest Python was 3.15 built DuckDB from source
    and failed: no wheel past 3.14. Too new a Python looks for a supported
    one; none found is a sentence, not a compiler error."""
    import subprocess as sp
    assert launcher.base_python((3, 13)) == [launcher.sys.executable]
    have = {"python3.13": "/usr/bin/python3.13"}
    monkeypatch.setattr(launcher.os, "name", "posix")
    monkeypatch.setattr(launcher.shutil, "which", lambda name: have.get(name))
    monkeypatch.setattr(launcher.subprocess, "run", lambda *a, **k: sp.CompletedProcess(a, 0))
    assert launcher.base_python((3, 15)) == ["/usr/bin/python3.13"]
    have.clear()
    with pytest.raises(SystemExit):
        launcher.base_python((3, 15))


@pytest.mark.parametrize("minor", [8, 9, 10])
def test_unsupported_python_is_rejected_before_loading_backend(tmp_path: Path, minor: int) -> None:
    import subprocess
    import sys

    script = tmp_path / "sp.py"
    script.write_bytes(LAUNCHER.read_bytes())
    check = (
        f"import runpy, sys; sys.version_info = (3, {minor}, 0); "
        f"sys.version = '3.{minor}.0'; "
        "runpy.run_path(sys.argv[1], run_name='__main__')"
    )
    out = subprocess.run(
        [sys.executable, "-c", check, str(script), "run", "--prod"],
        capture_output=True, encoding="utf-8", check=False,
    )
    assert out.returncode == 1
    assert not out.stdout
    lines = out.stderr.splitlines()
    assert len(lines) == 1, out.stderr
    assert lines[0].startswith(f"[sp] ERROR: Python 3.11+ is needed, this is 3.{minor}.0 — ")
    assert not (tmp_path / ".sp").exists()


@pytest.mark.parametrize(
    ("args", "electron_installed"),
    [
        (["run"], False), (["run", "--prod"], False),
        (["up"], False), (["up", "--dev"], False),
        (["restart"], False), (["open"], False),
        (["window"], True), (["window"], False),
    ],
)
def test_missing_venv_refuses_before_creating_state(launcher, monkeypatch, tmp_path, capsys, args, electron_installed) -> None:
    state = tmp_path / ".sp"
    monkeypatch.setattr(launcher, "STATE", state)
    monkeypatch.setattr(launcher, "venv_python", lambda: tmp_path / "missing-python")
    monkeypatch.setattr(launcher, "running", lambda: False)
    monkeypatch.setattr(launcher, "health", lambda: None)
    monkeypatch.setattr(launcher, "MODE_FILE", state / "mode")
    monkeypatch.setattr(launcher, "PID_FILE", state / "supervisor.pid")
    monkeypatch.setattr(launcher, "supervisor_pid", lambda: None)
    monkeypatch.setattr(launcher, "stop_children", lambda: None)
    monkeypatch.setattr(launcher.time, "sleep", lambda _: None)
    electron = tmp_path / "electron"
    if electron_installed:
        electron.touch()
    monkeypatch.setattr(launcher, "electron_bin", lambda: electron)
    monkeypatch.setattr(launcher.shutil, "which", lambda _name: str(tmp_path / "npm"))

    def unexpected_install(*_args, **_kwargs):
        pytest.fail("the Electron installation was attempted before startup preflight")

    monkeypatch.setattr(launcher.subprocess, "run", unexpected_install)
    find_spec = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None if name == "ensurepip" else find_spec(name))

    with pytest.raises(SystemExit) as stopped:
        launcher.main(args)

    assert stopped.value.code == 1
    assert capsys.readouterr().err.splitlines() == [
        "[sp] ERROR: Python's venv module is missing — on Debian or Ubuntu: sudo apt install python3-venv",
    ]
    assert not state.exists()


def test_too_old_a_python_says_how_to_get_one_on_this_system(launcher, monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Ubuntu 22.04 ships 3.10, macOS's own python3 is 3.9: the refusal names
    the install command for the system, not only "a newer Python"."""
    monkeypatch.setattr(launcher, "WINDOWS", True)
    assert "python.org/downloads/windows" in launcher.python_hint()
    monkeypatch.setattr(launcher, "WINDOWS", False)
    monkeypatch.setattr(launcher.sys, "platform", "darwin")
    assert "brew install python@3.12" in launcher.python_hint()
    monkeypatch.setattr(launcher.sys, "platform", "linux")
    release = tmp_path / "os-release"
    real = launcher.Path
    monkeypatch.setattr(launcher, "Path", lambda p, *a: release if p == "/etc/os-release" else real(p, *a))
    release.write_text('ID=ubuntu\nVERSION_ID="22.04"\n', encoding="utf-8")
    assert "sudo apt install python3.12 python3.12-venv" in launcher.python_hint()
    assert "deadsnakes" in launcher.python_hint()
    release.write_text("ID=arch\n", encoding="utf-8")
    assert "python.org/downloads" in launcher.python_hint()


def test_an_env_with_a_byte_order_mark_or_in_another_encoding(launcher) -> None:
    """Notepad's BOM made the first key "\\ufeffSP_DATA_ROOT", which nothing
    read; an "ANSI" .env crashed every command with a traceback."""
    launcher.ENV_FILE.write_bytes("\ufeffSP_DATA_ROOT=/data\n".encode("utf-8"))
    assert launcher.read_env() == {"SP_DATA_ROOT": "/data"}
    launcher.ENV_FILE.write_bytes("SP_DATA_ROOT=C:\\Users\\Jörg\\sp\n".encode("cp1252"))
    with pytest.raises(SystemExit, match=r"^\[sp\] \.env is not UTF-8"):
        launcher.read_env()


def test_sp_sh_skips_an_interpreter_that_does_not_run(tmp_path: Path) -> None:
    """A pyenv shim is on PATH for every version pyenv knows and fails for
    one not installed; it used to be taken on its name alone."""
    import os
    import shutil
    if os.name == "nt":
        pytest.skip("sp.sh is the POSIX launcher; Windows has sp.py")
    import subprocess
    root = Path(__file__).resolve().parents[2]
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    shim = bin_ / "python3.14"
    shim.write_text("#!/bin/sh\necho 'pyenv: python3.14: command not found' >&2\nexit 127\n")
    shim.chmod(0o755)
    real = bin_ / "python3.12"
    real.write_text("#!/bin/sh\necho python3.12\n")
    real.chmod(0o755)
    (bin_ / "dirname").symlink_to(shutil.which("dirname"))
    shutil.copy(root / "sp.sh", tmp_path / "sp.sh")
    got = subprocess.run(["/bin/bash", str(tmp_path / "sp.sh")], env={"PATH": str(bin_)},
                         capture_output=True, text=True, timeout=10)
    assert got.stdout.strip() == "python3.12" and got.returncode == 0


@pytest.mark.parametrize(("mode", "expected"), [("dev", ["--dev"]), ("prod", []), (None, [])])
def test_restart_checks_prerequisites_and_restores_mode(launcher, tmp_path, monkeypatch, mode, expected):
    mode_file = tmp_path / "mode"
    if mode:
        mode_file.write_text(mode, encoding="utf-8")
    monkeypatch.setattr(launcher, "MODE_FILE", mode_file)
    calls = []
    monkeypatch.setattr(launcher, "check_python_prerequisites", lambda: calls.append("check"))

    def stop():
        calls.append("down")
        mode_file.unlink(missing_ok=True)

    monkeypatch.setattr(launcher, "cmd_down", stop)
    monkeypatch.setattr(launcher.time, "sleep", lambda _: None)
    monkeypatch.setattr(launcher, "cmd_up", lambda args: calls.append(("up", args)))
    launcher.main(["restart"])
    assert calls == ["check", "down", ("up", expected)]


def test_logs_tail_and_follow_close_the_files(launcher, tmp_path, monkeypatch, capsys):
    app, supervisor = tmp_path / "app.log", tmp_path / "supervisor.log"
    app.write_text("old line\n" + "recent line\n" * 50, encoding="utf-8")
    supervisor.write_text("started\n", encoding="utf-8")
    monkeypatch.setattr(launcher, "ROOT", tmp_path)
    monkeypatch.setattr(launcher, "APP_LOG", app)
    monkeypatch.setattr(launcher, "LOG_FILE", supervisor)
    monkeypatch.setattr(launcher, "record_launcher_python", lambda: None)
    handles = []

    def track(*args, **kwargs):
        handle = open(*args, **kwargs)
        handles.append(handle)
        return handle

    def next_poll(_):
        if app.stat().st_size != initial_size:
            raise KeyboardInterrupt
        with app.open("a", encoding="utf-8") as handle:
            handle.write("new line\n")

    initial_size = app.stat().st_size
    monkeypatch.setattr(launcher, "open", track, raising=False)
    monkeypatch.setattr(launcher.time, "sleep", next_poll)
    launcher.main(["logs"])
    output = capsys.readouterr().out
    assert "old line" not in output and output.count("recent line") == 50
    assert output.count("new line") == 1 and "started" in output
    assert len(handles) == 2 and all(handle.closed for handle in handles)


@pytest.mark.parametrize("setting", ["on", "off"])
def test_terminal_command_sends_the_setting_and_closes_the_response(launcher, monkeypatch, setting):
    import io
    import json

    reply = io.BytesIO(b"{}")
    requests = []
    monkeypatch.setattr(launcher, "record_launcher_python", lambda: None)
    monkeypatch.setattr(launcher, "running", lambda: True)
    monkeypatch.setattr(launcher, "base_url", lambda: "http://example.invalid")
    monkeypatch.setattr(launcher, "operator_cookie", lambda: "session=test")
    monkeypatch.setattr(launcher, "settings", dict)

    def send(req, timeout):
        requests.append(req)
        return reply

    monkeypatch.setattr(launcher.urllib.request, "urlopen", send)
    launcher.main(["terminal", setting])
    req, = requests
    assert (req.get_method(), req.full_url) == ("POST", "http://example.invalid/api/settings")
    assert req.get_header("Cookie") == "session=test"
    assert json.loads(req.data) == {"values": {"terminal.enabled": setting == "on"}}
    assert reply.closed


# ---------------------------------------------------------------------------
# A stop lets every server stop by itself, and kills it only after the promised time
# ---------------------------------------------------------------------------

process_groups = pytest.mark.skipif(os.name == "nt", reason="POSIX process-group kill: Windows ends a server with taskkill /F")

#: Stands for the server. It notes what happens to it, and stops as many seconds after the first signal as it is told.
SERVER = '''
import os
import signal
import sys
import time
from pathlib import Path

folder, name, takes = Path(os.environ["STANDIN"]), os.environ.get("STANDIN_NAME", "server"), float(os.environ["STANDIN_TAKES"])
born, asked = time.monotonic(), []


def note(what):
    with open(folder / f"{name}.notes", "a", encoding="utf-8") as out:
        out.write(f"{what} {time.monotonic()}\\n")


def ask(*_):
    asked.append(time.monotonic())
    note("asked")


signal.signal(signal.SIGTERM, ask)
note("started")
(folder / "serving").touch()
while time.monotonic() < (asked[0] + takes if asked else born + 60):
    # Whole or not at all: the test kills this program, and a file cut off between its emptying and its writing reads as nothing.
    (folder / f"{name}.beat.part").write_text(str(time.monotonic()), encoding="utf-8")
    os.replace(folder / f"{name}.beat.part", folder / f"{name}.beat")
    time.sleep(0.02)
(folder / "serving").unlink(missing_ok=True)
note("ended")
'''

#: sp.py itself with a folder of its own for everything: named sp.py, as the commands of its processes are read.
SHIM = '''
import importlib.util
import os
import sys
import threading
from pathlib import Path

over = threading.Timer(90, os._exit, (3,))      # whatever becomes of the test, nothing of it stays
over.daemon = True
over.start()
spec = importlib.util.spec_from_file_location("launcher", os.environ["STANDIN_LAUNCHER"])
sp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sp)
sp._state_lock()                                # read from beside the real one, and kept
sp.__file__ = __file__
sp.ROOT = sp.STATE = Path(__file__).parent
for name, file in {"PID_FILE": "supervisor.pid", "MODE_FILE": "mode", "LOG_FILE": "server.log", "APP_LOG": "sp.log",
                   "ENV_FILE": ".env", "CHILDREN": "children"}.items():
    setattr(sp, name, sp.STATE / file)
sp.venv_python = lambda: Path(sys.executable)
sp.preflight = lambda **_: None
sp.builds_ui = lambda dev: False
sp.install_backend = lambda: False
sp.health = lambda: "ok" if (sp.STATE / "serving").exists() else ""
sp.STOP_TIMEOUT_S = float(os.environ.get("STANDIN_TIMEOUT", 10))
sp.main(sys.argv[1:])
'''


class Standin:
    """Stand-ins for the server: started by the launcher's own supervisor and run, or left behind by one."""

    def __init__(self, launcher, folder: Path) -> None:
        self.launcher, self.folder, self.left = launcher, folder, []
        (folder / "backend" / "backend").mkdir(parents=True)
        (folder / "backend" / "backend" / "server.py").write_text(SERVER, encoding="utf-8")
        (folder / "sp.py").write_text(SHIM, encoding="utf-8")

    def env(self, **more: object) -> dict[str, str]:
        return {**os.environ, "STANDIN": str(self.folder), "STANDIN_LAUNCHER": str(LAUNCHER),
                "SP_DATA_ROOT": str(self.folder / "data"), **{key: str(value) for key, value in more.items()}}

    def sp(self, command: str, **more: object) -> subprocess.Popen:
        return subprocess.Popen([sys.executable, str(self.folder / "sp.py"), command], env=self.env(**more),
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def up(self, takes: float, timeout: float = 10) -> None:
        assert self.sp("up", STANDIN_TAKES=takes, STANDIN_TIMEOUT=timeout).wait(30) == 0
        # The run records its server a moment after it has started it.
        self.until(lambda: self.launcher.read_pids(self.launcher.CHILDREN))

    def orphan(self, name: str, takes: float) -> subprocess.Popen:
        proc = subprocess.Popen([sys.executable, "-m", "backend.server"], cwd=self.folder / "backend", process_group=0,
                                env=self.env(STANDIN_NAME=name, STANDIN_TAKES=takes))
        self.left.append(proc)
        self.until(lambda: self.notes(name))
        with open(self.launcher.CHILDREN, "a", encoding="utf-8") as out:
            out.write(self.launcher.stamp(proc.pid) + "\n")
        return proc

    def notes(self, name: str = "server") -> list[str]:
        return [what for what, _ in self.moments(name)]

    def moments(self, name: str = "server") -> list[tuple[str, float]]:
        try:
            lines = (self.folder / f"{name}.notes").read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        return [(line.split()[0], float(line.split()[1])) for line in lines]

    def lived_after_asked(self, name: str = "server") -> float:
        asked = next(at for what, at in self.moments(name) if what == "asked")
        return float((self.folder / f"{name}.beat").read_text(encoding="utf-8")) - asked

    @staticmethod
    def until(holds) -> None:
        for _ in range(1000):
            if holds():
                return
            time.sleep(0.02)
        pytest.fail("the stand-in did not get there in 20 s")


@pytest.fixture()
def standin(state, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    made = Standin(state, tmp_path)
    yield made
    monkeypatch.setattr(state, "STOP_TIMEOUT_S", 0.5, raising=False)
    state.cmd_down()
    for proc in made.left:
        proc.kill()
        proc.wait()


def took(what) -> float:
    began = time.monotonic()
    what()
    return time.monotonic() - began


#: What a stop may take more than the server or the deadline: a poll, and a busy machine..
TOLERANCE_S = 2.5


@process_groups
def test_down_waits_for_a_server_that_needs_eight_seconds(standin) -> None:
    """The supervisor ends at once; its run stops the server, and nobody asks the server a second time."""
    standin.up(takes=8)
    standin.launcher.cmd_down()
    assert standin.notes() == ["started", "asked", "ended"]
    assert not standin.launcher.CHILDREN.exists() and not standin.launcher.PID_FILE.exists()


@process_groups
def test_a_server_that_stops_quickly_is_not_waited_for_longer(standin) -> None:
    proc = standin.orphan("quick", takes=0.2)
    assert took(standin.launcher.cmd_down) < 0.2 + TOLERANCE_S
    assert proc.wait(5) == 0 and standin.notes("quick") == ["started", "asked", "ended"]


@process_groups
def test_a_server_that_never_stops_is_killed_after_the_deadline(standin, monkeypatch) -> None:
    monkeypatch.setattr(standin.launcher, "STOP_TIMEOUT_S", 3.0, raising=False)
    standin.up(takes=60, timeout=3)
    assert 3.0 <= took(standin.launcher.cmd_down) < 3.0 + TOLERANCE_S
    assert standin.notes() == ["started", "asked"]
    assert standin.lived_after_asked() > 2.0, "killed before its time"


@process_groups
def test_one_deadline_for_the_supervisor_and_all_servers(standin, monkeypatch) -> None:
    monkeypatch.setattr(standin.launcher, "STOP_TIMEOUT_S", 3.0, raising=False)
    supervisor = standin.orphan("supervisor", takes=60)
    standin.launcher.PID_FILE.write_text(standin.launcher.stamp(supervisor.pid), encoding="utf-8")
    standin.launcher.CHILDREN.unlink()
    servers = [standin.orphan(name, takes=60) for name in ("one", "two")]
    assert took(standin.launcher.cmd_down) < 3.0 + TOLERANCE_S
    assert [proc.wait(5) for proc in (supervisor, *servers)] == [-signal.SIGKILL] * 3


@process_groups
def test_two_servers_left_behind_share_one_deadline(standin, monkeypatch) -> None:
    monkeypatch.setattr(standin.launcher, "STOP_TIMEOUT_S", 3.0, raising=False)
    servers = [standin.orphan(name, takes=takes) for name, takes in (("slow", 0.5), ("stuck", 60))]
    assert 3.0 <= took(standin.launcher.stop_children) < 3.0 + TOLERANCE_S
    assert [proc.wait(5) for proc in servers] == [0, -signal.SIGKILL]
    assert standin.lived_after_asked("stuck") > 2.0, "killed before its time"


@process_groups
def test_a_stop_tells_the_next_start_its_moments_through_the_environment(standin) -> None:
    standin.up(takes=0.2)
    standin.launcher.cmd_down()
    assert {standin.launcher.STOP_AT, standin.launcher.LAUNCH_AT} <= os.environ.keys()


def test_what_a_stop_left_in_the_environment_is_gone_after_the_test() -> None:
    """The launcher is loaded as every test here loads it, with a ``monkeypatch`` of this test's own, undone by hand:
    the one pytest gives is undone after the test, where no test can look."""
    from tests.conftest import load_sp_py

    names = ("SP_SUPERVISOR_STOP_AT", "SP_SUPERVISOR_LAUNCH_AT")
    before = {name: os.environ.get(name) for name in names}
    own = pytest.MonkeyPatch()
    try:
        launcher = load_sp_py(own)
        assert (launcher.STOP_AT, launcher.LAUNCH_AT) == names
        os.environ.update({launcher.STOP_AT: "1.5", launcher.LAUNCH_AT: "2.5"})       # as cmd_down does
        own.undo()
        assert {name: os.environ.get(name) for name in names} == before
    finally:
        own.undo()
        for name, value in before.items():      # whatever the outcome, this test leaves nothing itself
            os.environ.pop(name, None) if value is None else os.environ.__setitem__(name, value)


@process_groups
def test_restart_starts_the_new_server_after_the_old_one_has_ended(standin) -> None:
    standin.up(takes=3)
    assert standin.sp("restart", STANDIN_TAKES=0).wait(40) == 0
    assert standin.notes() == ["started", "asked", "ended", "started"]


@process_groups
def test_a_second_down_leaves_the_stop_under_way_alone(standin) -> None:
    """The first was interrupted, or is still waiting: the supervisor is gone, the run is stopping its server."""
    standin.up(takes=3)
    first = standin.sp("down")
    standin.until(lambda: "asked" in standin.notes())
    standin.until(lambda: not standin.launcher.running())
    standin.launcher.cmd_down()
    assert first.wait(20) == 0
    assert standin.notes() == ["started", "asked", "ended"]


@process_groups
def test_a_server_whose_run_was_killed_is_asked_and_waited_for(standin) -> None:
    standin.up(takes=2)
    os.killpg(standin.launcher.supervisor_pid(), signal.SIGKILL)
    standin.until(lambda: not standin.launcher.running())
    standin.launcher.cmd_down()
    assert standin.notes() == ["started", "asked", "ended"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX zombie process state (Linux and macOS)")
def test_a_process_that_ended_is_not_alive_before_its_parent_waited_for_it(launcher) -> None:
    import psutil
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    assert launcher.alive(proc.pid)
    proc.kill()
    Standin.until(lambda: psutil.Process(proc.pid).status() == psutil.STATUS_ZOMBIE)
    os.kill(proc.pid, 0)                        # the system still answers for it
    assert not launcher.alive(proc.pid)
    proc.wait()


def test_the_launcher_tells_the_server_how_long_it_may_take(repo, monkeypatch) -> None:
    launcher, root, _, _ = repo
    monkeypatch.setenv("SP_DATA_ROOT", str(root / "data"))
    monkeypatch.setenv("SP_STOP_TIMEOUT_S", "99")           # handed on by somebody: the launcher's own number counts
    assert float(launcher.prepare(ui=False)["SP_STOP_TIMEOUT_S"]) == launcher.STOP_TIMEOUT_S == 10.0


@pytest.mark.parametrize("told, limits", [
    (None, (10, 6, 7.5, 9)), ("10.0", (10, 6, 7.5, 9)), ("5", (5, 1, 2.5, 4)), ("3", (3, 0.5, 0.5, 2))])
def test_the_server_plans_its_stop_below_the_time_it_was_told(told, limits) -> None:
    """`python -m backend.server` reads its own module twice, as __main__ and for uvicorn: both know the number."""
    code = ("import os, runpy; first = runpy.run_module('backend.server', run_name='first'); "
            "from backend import config, disk_catalogue, server; "
            "print(first['WALK_STOP_S'], 'SP_STOP_TIMEOUT_S' in os.environ, "
            "config.STOP_TIMEOUT_S, disk_catalogue.STOP_BUILD_S, server.WALK_STOP_S, server.LOG_STOP_S)")
    env = {**os.environ, **({"SP_STOP_TIMEOUT_S": told} if told else {})}
    got = subprocess.run([sys.executable, "-c", code], cwd=LAUNCHER.parent / "backend", env=env, capture_output=True,
                         text=True, timeout=120)
    assert got.returncode == 0, got.stderr
    first, handed_on, *numbers = got.stdout.split()
    whole, build, walk, writer = map(float, numbers)
    assert (whole, build, walk, writer) == limits and float(first) == walk and handed_on == "False"
    assert build <= walk < writer < whole
