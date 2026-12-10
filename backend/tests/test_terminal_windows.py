"""The Windows terminal, on every system: what can be checked without Windows.

- the pure parts: the shell a Windows terminal runs, quoting for PowerShell
  and cmd, the commands built for them, what degrades without tmux;
- the Windows pty path (routers/terminal.WinPtySession over conpty.ConPty)
  with a stand-in for pywinpty's ``PTY``: the same calls, an echo for a
  shell, a real process for its pid (so killing the tree is real too);
- the plain terminal (no tmux) end to end on this system's own pty: what a
  Windows terminal is, with sleep, wake and restore.

The real ConPTY runs in tests/test_conpty.py, on Windows only.
"""

from __future__ import annotations

import base64
import json
import os
import queue
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest
from anyio import move_on_after
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketTestSession

from backend import conpty, termlib
from backend.routers import terminal
from backend.server import create_app

# ---------------------------------------------------------------------------
# The shell, and the family its commands are written for
# ---------------------------------------------------------------------------


def _which(*present: str):
    table = {"pwsh": r"C:\Program Files\PowerShell\7\pwsh.exe",
             "powershell": r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
             "cmd": r"C:\Windows\system32\cmd.exe"}
    return lambda name: table[name] if name in present else None


def test_a_windows_terminal_runs_powershell_7_then_windows_powershell_then_cmd() -> None:
    argv = termlib.windows_shell(_which("pwsh", "powershell", "cmd"), env={})
    assert argv[0].endswith("pwsh.exe") and argv[1:4] == ["-NoLogo", "-NoExit", "-EncodedCommand"]
    # UTF-8 both ways, said in a string the command line cannot take apart.
    said = base64.b64decode(argv[4]).decode("utf-16-le")
    assert "[Console]::OutputEncoding" in said and "UTF8Encoding" in said and "$OutputEncoding" in said
    assert termlib.windows_shell(_which("powershell"), env={})[0].endswith("powershell.exe")
    assert termlib.windows_shell(_which(), env={"ComSpec": r"C:\Windows\system32\cmd.exe"}) == \
        [r"C:\Windows\system32\cmd.exe", "/K", "chcp 65001>nul"]
    assert termlib.windows_shell(_which(), env={})[0] == "cmd.exe"


@pytest.mark.parametrize(("program", "state", "reason"), [
    ("python", "up", "process_running"),
    ("pwsh", "down", "process_stopped"),
    ("", "down", "process_stopped"),
])
def test_windows_plain_service_status_uses_its_conpty_foreground(client, data_root, monkeypatch, program, state, reason):
    sid = "taaaa1111"
    termlib.put(data_root, {"id": sid, "backend": "plain", "role": "server"})
    monkeypatch.setattr(client.app.state.terminal_hub, "_plain_snapshot",
                        lambda _: ({sid: {"fg": program, "pid": 2345}}, set()))
    monkeypatch.setattr(termlib, "WINDOWS", True)
    monkeypatch.setattr(termlib, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(terminal.codexdelivery, "control_status", lambda: ("down", "socket_unsupported", False))
    response = client.get("/api/terminal/services")
    assert response.status_code == 200, response.text
    service = next(row for row in response.json()["services"] if row["id"] == sid)
    assert (service["state"], service["reason"]) == (state, reason)


def test_a_shell_is_known_by_its_program_name() -> None:
    fam = termlib.family_of
    assert fam(r"C:\Program Files\PowerShell\7\pwsh.exe") == "powershell"
    assert fam(r"C:\Windows\System32\WindowsPowerShell\v1.0\PowerShell.EXE") == "powershell"
    assert fam(r"C:\Windows\system32\cmd.exe") == "cmd"
    assert fam("/usr/bin/pwsh") == "powershell"
    assert fam("/bin/bash") == fam("/usr/bin/fish") == fam("") == "bash"


def test_on_windows_the_commands_are_built_for_the_terminals_shell(monkeypatch) -> None:
    monkeypatch.setattr(termlib, "WINDOWS", True)
    monkeypatch.setattr(termlib, "windows_shell", lambda *a, **k: [r"C:\pwsh\pwsh.exe", "-NoLogo"])
    assert termlib.plain_shell()[0] == r"C:\pwsh\pwsh.exe" and termlib.command_family() == "powershell"
    assert termlib.start_command("claude", {"id": "tk_1", "title": "x"}).startswith("claude 'Work on")
    monkeypatch.setattr(termlib, "windows_shell", lambda *a, **k: ["cmd.exe", "/K", "chcp 65001>nul"])
    assert termlib.command_family() == "cmd"
    assert termlib.start_command("codex", {"id": "tk_1", "title": "x"}).startswith(f'{termlib.codex_in_terminal()} "Work on')
    # Typed as built: there is no bash on Windows to hand it to.
    assert termlib.typed_form("claude 'a b'", r"C:\pwsh\pwsh.exe") == "claude 'a b'"
    monkeypatch.setattr(termlib, "WINDOWS", False)
    # On macOS and Linux nothing changed: bash quoting, and other shells hand it to bash.
    assert termlib.command_family() == "bash"
    assert termlib.typed_form("claude $'x'", "/usr/bin/pwsh").startswith("bash -lc 'eval")


# ---------------------------------------------------------------------------
# Quoting for PowerShell and cmd
# ---------------------------------------------------------------------------


def test_a_powershell_argument_expands_nothing_and_stays_one_argument() -> None:
    q = termlib.ps_quote
    assert q("It's") == "'It''s'"
    # PowerShell reads the curly single quotes as quotes too: doubled as well.
    assert q("it\u2019s") == "'it\u2019\u2019s'"
    # Nothing in single quotes is expanded: $, backtick, $( ) stay text.
    assert q("$env:SECRET `n $(calc)") == "'$env:SECRET `n $(calc)'"
    # A line break would end the line typed: a space. A " is a ' (a .cmd splits at it).
    assert q('a\nb\r\nc\td "e"') == "'a b c d ''e'''"
    # cmd (under an npm .cmd) expands %NAME% even inside quotes: full-width.
    assert q("50% of %PATH%") == "'50\uff05 of \uff05PATH\uff05'"
    # Keys a terminal would act on are dropped; a trailing \\ would escape the closing quote.
    assert q("a\x1b[2Jb\x03c\\\\") == "'a[2Jbc'"
    # A path keeps its characters.
    assert q(r"C:\Users\o'neil\50%", literal=True) == r"'C:\Users\o''neil\50%'"


def test_a_cmd_argument_has_nothing_left_that_acts_inside_quotes() -> None:
    q = termlib.cmd_quote
    got = q('a & b | c > d ^ e "f" %PATH% !x!')
    assert got == "\"a & b | c > d ^ e 'f' \uff05PATH\uff05 !x!\""
    assert got.count('"') == 2
    assert q('C:\\work\\my "dir"', literal=True) == '"C:\\work\\my dir"'


def test_a_task_started_on_windows_carries_its_text_safely() -> None:
    task = {"id": "tk_1", "title": "It's \"quoted\" & 100%", "description": "line1\nline2 `whoami` $(calc)"}
    ps = termlib.start_command("claude", task, "powershell")
    assert ps == ("claude 'Work on the Slightly Parallel task tk_1 \u00b7 It''s ''quoted'' & 100\uff05.  "
                  "line1 line2 `whoami` $(calc)'")
    assert termlib.start_command("opencode", task, "powershell").startswith("opencode --prompt 'Work")
    cmd = termlib.start_command("claude", task, "cmd")
    assert cmd.startswith('claude "Work on') and cmd.count('"') == 2 and "%" not in cmd
    # Long text is cut where cmd's line limit still holds it.
    long = termlib.start_command("claude", {"id": "tk_2", "title": "t", "description": "x" * 5000}, "cmd")
    assert len(long) < 8191


def test_a_fork_on_windows_changes_folder_the_way_its_shell_does() -> None:
    ps = termlib.fork_command("claude-code", "abc-1", r"C:\work\o'neil", "go on", "powershell")
    assert ps == r"Set-Location -LiteralPath 'C:\work\o''neil'; if ($?) { claude -r abc-1 --fork-session 'go on' }"
    cmd = termlib.fork_command("codex", "abc-1", r"C:\work", "go on", "cmd")
    assert cmd == f'cd /d "C:\\work" && {termlib.codex_in_terminal()} fork abc-1 "go on"'
    assert len(termlib.fork_command("claude-code", "abc-1", r"C:\w", "y" * 200_000, "powershell")) < 8191
    # bash: as before.
    assert termlib.fork_command("claude-code", "abc-1", "/w", "go", "bash") == "cd /w && claude -r abc-1 --fork-session $'go'"


# ---------------------------------------------------------------------------
# What degrades without tmux
# ---------------------------------------------------------------------------


def test_windows_never_uses_tmux_even_with_one_on_the_path(monkeypatch) -> None:
    monkeypatch.setattr(termlib.shutil, "which", lambda name: "/usr/bin/tmux" if name == "tmux" else None)
    monkeypatch.setattr(termlib, "WINDOWS", True)
    assert termlib.tmux_path() is None
    assert termlib.uses_tmux({"terminal.keep": "tmux"}) is False
    assert termlib.tmux_server_pid(Path(".")) == "" and termlib.tmux_panes(Path(".")) == {}
    assert termlib.tmux_version() == ""
    # Restore offers no plain terminal: nothing tells how it ended.
    assert termlib.lost([{"id": "a", "state": "ended", "backend": "plain", "server": "1"}], "") == []


def test_the_program_in_a_plain_windows_terminal_comes_from_its_process_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No foreground process group on Windows: the newest process at the
    bottom of the shell's tree. Run here on real processes (psutil)."""
    ready = tmp_path / "leaf-ready"
    child_code = (
        "import os, pathlib, sys, time; "
        "time.sleep(1); pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(30)"
    )
    code = ("import subprocess, sys, time; "
            "subprocess.Popen([sys.executable, '-c', *sys.argv[1:]]); time.sleep(30)")
    shell = subprocess.Popen([sys.executable, "-c", code, child_code, str(ready)])
    process_name = psutil.Process.name

    def name(process: psutil.Process) -> str:
        # Both processes use the same interpreter. Give the outer process
        # its own name so finding it instead of the ready leaf fails the test.
        if process.pid == shell.pid:
            return "stand-shell"
        # Reproduce macOS returning the loader name on the first lookup.
        if process.ppid() == shell.pid and not ready.exists():
            deadline = time.monotonic() + 10
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ready.exists(), "the leaf did not finish starting"
            return "bootstrap-python"
        return process_name(process)

    monkeypatch.setattr(psutil.Process, "name", name)
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                leaf_pid = int(ready.read_text())
                break
            except (FileNotFoundError, ValueError):
                time.sleep(0.05)
        else:
            pytest.fail("the leaf did not report its PID after starting")
        assert leaf_pid in {child.pid for child in psutil.Process(shell.pid).children(recursive=True)}
        child = psutil.Process(leaf_pid)
        want = os.path.basename(child.name())
        want = want[:-4] if want.lower().endswith(".exe") else want
        assert termlib.foreground_of_pid(shell.pid) == want
        conpty.kill_tree(shell.pid)
        shell.wait(timeout=10)
        # The grandchild too (killed, not yet gone the moment after: waited for).
        _, alive = psutil.wait_procs([child], timeout=10)
        assert not alive or alive[0].status() == psutil.STATUS_ZOMBIE
    finally:
        if shell.poll() is None:
            conpty.kill_tree(shell.pid)
            shell.wait(timeout=10)
    assert termlib.foreground_of_pid(shell.pid) == ""


def test_the_environment_block_is_what_windows_takes() -> None:
    block = conpty.env_block({"b": "2", "A": "1", "SP_TERMINAL": "t1", "=C:": "x", "BAD": "a\0b"})
    assert block == "A=1\0b=2\0SP_TERMINAL=t1\0"


def test_sizes_stay_inside_sixteen_bits() -> None:
    assert terminal._size(99999, -3) == (1000, 1)
    assert terminal._size(120, 40) == (120, 40)


def test_a_woken_plain_terminal_types_what_it_wakes_with() -> None:
    assert terminal._pending({"command": "echo once"}) == "echo once"
    assert terminal._pending({"command": "echo once", "woken_at": "x", "wake": ""}) == ""
    assert terminal._pending({"command": "claude 'task'", "woken_at": "x", "wake": "claude -r abc"}) == "claude -r abc"


# ---------------------------------------------------------------------------
# The Windows pty path, with a stand-in for pywinpty
# ---------------------------------------------------------------------------


class FakeError(Exception):
    pass


class FakePTY:
    """pywinpty's PTY as conpty.py uses it: a real process for the pid (a
    sleeping Python), an echo for the shell's output, "exit" ends it."""

    made: list["FakePTY"] = []

    def __init__(self, cols: int, rows: int, backend: int | None = None):
        self.size = (cols, rows)
        self.backend = backend
        self.out: queue.Queue[str] = queue.Queue()
        self.cancelled = False
        self.written: list[str] = []
        self.previous_write_bytes = 0
        FakePTY.made.append(self)

    def spawn(self, appname, cmdline=None, cwd=None, env=None):
        self.appname, self.cmdline, self.cwd, self.env = appname, cmdline, cwd, env
        self.proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.out.put("PS C:\\> ")
        return True

    @property
    def pid(self):
        return self.proc.pid

    def read(self, blocking=False):
        if not blocking:
            try:
                return self.out.get_nowait()
            except queue.Empty:
                return ""
        while True:
            try:
                return self.out.get(timeout=0.02)
            except queue.Empty:
                pass
            if self.cancelled:
                self.cancelled = False
                raise FakeError("The I/O operation has been aborted")
            if self.proc.poll() is not None:
                raise FakeError("Standard out reached EOF")

    def write(self, text):
        self.written.append(text)
        self.out.put(text)
        if "exit\r" in text:
            self.proc.kill()
            self.proc.wait()
        count = len(text.encode("utf-8"))
        if self.backend == 1:
            return count
        # pywinpty's asynchronous ConPTY may report the previous submission.
        previous = self.previous_write_bytes
        self.previous_write_bytes = count
        return previous

    def set_size(self, cols, rows):
        self.size = (cols, rows)
        self.out.put(f"[size {cols}x{rows}]")

    def isalive(self):
        return self.proc.poll() is None

    def cancel_io(self):
        self.cancelled = True
        return True


FAKE = SimpleNamespace(PTY=FakePTY, WinptyError=FakeError, Backend=SimpleNamespace(ConPTY=0, WinPTY=1))


def _drain(con: conpty.ConPty, want: str, timeout: float = 5.0) -> str:
    seen = ""
    end = time.time() + timeout
    while want not in seen and time.time() < end:
        seen += con.read().decode()
    return seen


def test_a_conpty_reads_writes_resizes_and_ends_with_its_whole_tree() -> None:
    con = conpty.ConPty(["C:\\pwsh.exe", "-NoLogo", "-EncodedCommand", "a b"], "C:\\work", 80, 24,
                        {"SP_TERMINAL": "t1"}, module=FAKE)
    fake = FakePTY.made[-1]
    try:
        assert fake.backend == 0 and fake.appname == "C:\\pwsh.exe"
        assert fake.cmdline == '-NoLogo -EncodedCommand "a b"' and fake.cwd == "C:\\work"
        assert fake.env == "SP_TERMINAL=t1\0"
        assert "PS C:\\>" in _drain(con, "PS C:\\>")
        assert con.write("echo ünï ✓\r".encode()) == "written"
        assert "echo ünï ✓" in _drain(con, "✓")
        assert con.write(b"x\r") == "written"
        assert "x\r" in _drain(con, "x\r")

        con.resize(120, 40)
        assert "[size 120x40]" in _drain(con, "[size")
        assert con.alive() and con.foreground()
        con.kill()
        fake.proc.wait(timeout=10)
        assert con.read() == b"" and not con.alive()
    finally:
        if fake.proc.poll() is None:
            fake.proc.kill()
            fake.proc.wait()
    con.release()
    assert con.read() == b""
    assert con.write(b"not replayed\r") == "failed"


def test_conpty_error_after_first_chunk_is_uncertain_and_never_resends(monkeypatch) -> None:
    con = conpty.ConPty(["cmd.exe"], "", 80, 24, {}, module=FAKE)
    fake = FakePTY.made[-1]
    first_chunk = "x" * 8192
    frame = first_chunk + "possible Enter\r"
    attempts = []

    def partial_then_error(text):
        attempts.append(text)
        fake.written.append(text[:8192])
        raise FakeError("The input pipe stopped after one chunk")

    try:
        monkeypatch.setattr(fake, "write", partial_then_error)
        assert con.write(frame.encode()) == "uncertain"
        assert attempts == [frame] and fake.written == [first_chunk]
    finally:
        con.kill()
        fake.proc.wait(timeout=10)


def test_windows_session_reads_queued_output_in_fewer_chunks_without_losing_bytes(tmp_path: Path) -> None:
    session = terminal.WinPtySession("batch", ["cmd.exe"], str(tmp_path), 80, 24, {}, module=FAKE)
    fake = FakePTY.made[-1]
    try:
        assert session.read_chunk() == b"PS C:\\> "  # the prompt is sent even without a second read ready
        fragments = [f"{i:04d}:✓ \x1b[32mhello\x1b[0m\r\n" for i in range(6000)]
        for fragment in fragments:
            fake.out.put_nowait(fragment)
        fake.proc.kill()
        fake.proc.wait(timeout=10)

        chunks = list(iter(session.read_chunk, b""))
        assert b"".join(chunks) == "".join(fragments).encode()
        assert 1 < len(chunks) < len(fragments) // 100
        assert all(len(chunk) <= 64 * 1024 for chunk in chunks)
    finally:
        session.close()


def test_windows_session_coalesces_an_active_burst_and_flushes_after_idle(tmp_path: Path, monkeypatch) -> None:
    session = terminal.WinPtySession("batch", ["cmd.exe"], str(tmp_path), 80, 24, {}, module=FAKE)
    fake = FakePTY.made[-1]
    now = 1.0
    waits = []

    def yield_to_producer(seconds):
        waits.append(seconds)
        fake.out.put_nowait("+line 2")
        fake.out.put_nowait("+line 3")

    monkeypatch.setattr(conpty, "time", SimpleNamespace(perf_counter=lambda: now, sleep=yield_to_producer))
    try:
        assert session.read_chunk() == b"PS C:\\> "
        assert not waits

        now += 0.001  # another small fragment in the same burst
        fake.out.put_nowait("line 1")
        assert session.read_chunk() == b"line 1+line 2+line 3"
        assert len(waits) == 1

        now += 1.0
        fake.out.put_nowait("prompt>")
        assert session.read_chunk() == b"prompt>"
        assert len(waits) == 1
    finally:
        session.close()


def test_windows_session_collects_more_fragments_at_bulk_output_rate(tmp_path: Path, monkeypatch) -> None:
    session = terminal.WinPtySession("batch", ["cmd.exe"], str(tmp_path), 80, 24, {}, module=FAKE)
    fake = FakePTY.made[-1]
    now = 1.0
    waits = []

    def yield_to_producer(seconds):
        waits.append(seconds)
        if seconds >= 0.010:
            fake.out.put_nowait("later fragment")

    monkeypatch.setattr(conpty, "time", SimpleNamespace(perf_counter=lambda: now, sleep=yield_to_producer))
    try:
        bulk = "line ✓\r\n" * 500
        fake.out.put_nowait(bulk)
        assert session.read_chunk().endswith(bulk.encode())
        assert not waits

        now += 0.030  # still close to the previous bulk batch
        fake.out.put_nowait("first fragment+")
        assert session.read_chunk() == b"first fragment+later fragment"
        assert len(waits) == 1

        now += 1.0
        fake.out.put_nowait("prompt>")
        assert session.read_chunk() == b"prompt>"
        assert len(waits) == 1
    finally:
        session.close()


def test_a_conpty_whose_shell_exits_reads_to_the_end() -> None:
    con = conpty.ConPty(["cmd.exe"], "", 80, 24, {}, module=FAKE)
    fake = FakePTY.made[-1]
    assert fake.cmdline is None and fake.cwd is None
    con.write(b"exit\r")
    seen = b""
    while True:
        chunk = con.read()
        if not chunk:
            break
        seen += chunk
    assert b"exit" in seen and not con.alive()


def test_a_read_error_while_the_shell_lives_is_retried(monkeypatch) -> None:
    con = conpty.ConPty(["cmd.exe"], "", 80, 24, {}, module=FAKE)
    fake = FakePTY.made[-1]
    try:
        fake.cancelled = True          # one aborted read, the shell still alive
        con.write(b"after\r")
        assert "after" in _drain(con, "after")
    finally:
        con.kill()
        fake.proc.wait(timeout=10)


def test_legacy_winpty_uses_the_synchronous_count(monkeypatch) -> None:
    class NoConPTY(FakePTY):
        def __init__(self, cols, rows, backend=None):
            if backend == 0:
                raise FakeError("ConPTY is not available")
            super().__init__(cols, rows, backend)
    con = conpty.ConPty(["cmd.exe"], "", 80, 24, {}, module=SimpleNamespace(PTY=NoConPTY, WinptyError=FakeError,
                                                                             Backend=FAKE.Backend))
    fake = FakePTY.made[-1]
    try:
        assert fake.backend == FAKE.Backend.WinPTY
        assert con.write("x✓".encode()) == "written"
        monkeypatch.setattr(fake, "write", lambda _: 0)
        assert con.write(b"keys\r") == "failed"
        monkeypatch.setattr(fake, "write", lambda _: 2)
        assert con.write(b"keys\r") == "uncertain"
    finally:
        con.kill()
        fake.proc.wait(timeout=10)


def test_without_pywinpty_the_terminal_says_what_to_install(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(conpty, "load", lambda: None)
    with pytest.raises(RuntimeError, match="pywinpty"):
        conpty.ConPty(["cmd.exe"], "", 80, 24, {})
    root = tmp_path / "data"
    (root / "projects").mkdir(parents=True)
    monkeypatch.setattr(terminal, "SUPPORTED", False)
    monkeypatch.setattr(terminal, "UNSUPPORTED", conpty.MISSING)
    with TestClient(create_app(data_root=root, watch=False)) as c:
        assert c.post("/api/settings", json={"values": {"terminal.enabled": True}}).status_code == 200
        assert c.get("/api/terminal/state").json()["supported"] is False
        r = c.post("/api/terminal/sessions", json={"kind": "shell"})
        assert r.status_code == 501 and "pip install pywinpty" in r.json()["detail"]
        from starlette.websockets import WebSocketDisconnect
        with pytest.raises(WebSocketDisconnect) as e:
            with c.websocket_connect("/ws/terminal/t1?token=x") as ws:
                ws.receive_bytes()
        assert e.value.code == 4403 and e.value.reason == terminal.UNSUPPORTED_WS


# ---------------------------------------------------------------------------
# The routes on the Windows path (stand-in pywinpty), and plain on this system
# ---------------------------------------------------------------------------


@pytest.fixture()
def plain(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SHELL", "/bin/sh")
    root = tmp_path / "data"
    (root / "projects" / "alpha").mkdir(parents=True)
    work = tmp_path / "work"
    work.mkdir()
    (root / "integrations.csv").write_text(f"project,path\nalpha,{work}\n", encoding="utf-8")
    with TestClient(create_app(data_root=root, watch=False)) as c:
        assert c.post("/api/settings", json={"values": {"terminal.enabled": True, "terminal.keep": "plain"}}).status_code == 200
        yield c, root, work


def _until(ws: WebSocketTestSession, want: bytes, timeout: float = 8.0) -> bytes:
    async def read() -> bytes:
        seen = bytearray()
        # The deadline must cover a receive on a quiet socket as well.
        with move_on_after(timeout):
            while want not in seen:
                message = await ws._send_rx.receive()
                ws._raise_on_close(message)
                seen.extend(message["bytes"])
        return bytes(seen)

    return ws.portal.call(read)


def _row(c, sid: str) -> dict:
    return next(x for x in c.get("/api/terminal/sessions").json()["sessions"] if x["id"] == sid)


def test_quiet_terminal_confirms_each_opted_in_view_only_after_attach(plain, monkeypatch) -> None:
    from starlette.websockets import WebSocketDisconnect

    class QuietPTY(FakePTY):
        def spawn(self, *args, **kwargs):
            spawned = super().spawn(*args, **kwargs)
            self.out.get_nowait()
            return spawned

        def set_size(self, cols, rows):
            self.size = (cols, rows)

    c, _, _ = plain
    monkeypatch.setattr(termlib, "WINDOWS", True)
    monkeypatch.setattr(termlib, "windows_shell", lambda *a, **k: [r"C:\pwsh\pwsh.exe", "-NoLogo"])
    module = SimpleNamespace(PTY=QuietPTY, WinptyError=FakeError, Backend=FAKE.Backend)
    monkeypatch.setattr(terminal, "open_pty", lambda sid, argv, cwd, cols, rows, env:
                        terminal.WinPtySession(sid, argv, cwd, cols, rows, env, module=module))
    token = c.get("/api/terminal/state").json()["token"]
    sid = c.post("/api/terminal/sessions", json={"kind": "shell", "project": "alpha"}).json()["session"]["id"]
    path = f"/ws/terminal/{sid}?token={token}"

    async def first_frame(view):
        with move_on_after(2):
            return await view._send_rx.receive()
        return None

    with c.websocket_connect(path) as legacy:
        with c.websocket_connect(path + "&input_ready=1") as first:
            assert first.portal.call(first_frame, first) == {
                "type": "websocket.send", "text": '{"type":"terminal-ready"}',
            }
            with c.websocket_connect(path + "&input_ready=1") as second:
                assert second.portal.call(first_frame, second) == {
                    "type": "websocket.send", "text": '{"type":"terminal-ready"}',
                }
                first.send_json({"type": "input", "data": "once", "typed": True})
                assert b"once" in _until(legacy, b"once")
                assert b"once" in _until(second, b"once")
    with pytest.raises(WebSocketDisconnect) as refused:
        with c.websocket_connect(f"/ws/terminal/{sid}?token=wrong&input_ready=1") as view:
            view.receive_json()
    assert refused.value.code == 4401
    assert c.post(f"/api/terminal/sessions/{sid}/close", json={}).status_code == 200


def test_the_windows_path_through_the_routes(plain, monkeypatch) -> None:
    """Open, type, resize, sleep, wake (typing the wake command), close — the
    router's Windows session over a stand-in pywinpty, with termlib on Windows."""
    c, root, work = plain
    monkeypatch.setattr(termlib, "WINDOWS", True)
    monkeypatch.setattr(termlib, "windows_shell", lambda *a, **k: [r"C:\pwsh\pwsh.exe", "-NoLogo"])
    monkeypatch.setattr(terminal, "open_pty", lambda sid, argv, cwd, cols, rows, env:
                        terminal.WinPtySession(sid, argv, cwd, cols, rows, env, module=FAKE))
    tok = c.get("/api/terminal/state").json()["token"]
    assert c.get("/api/terminal/state").json()["windows"] is True
    s = c.post("/api/terminal/sessions", json={"kind": "shell", "project": "alpha", "role": "server",
                                              "command": "npm run dev", "label": "web"}).json()["session"]
    assert s["backend"] == "plain"
    # The pty is made when the terminal opens, before any view: listed live.
    fake = FakePTY.made[-1]
    assert fake.appname == r"C:\pwsh\pwsh.exe" and fake.cwd == str(work.resolve())
    assert _row(c, s["id"])["state"] != "ended"
    with c.websocket_connect(f"/ws/terminal/{s['id']}?token={tok}&cols=90&rows=30") as ws:
        # The first view gets what the shell printed before it came, at its size.
        assert b"PS C:" in _until(ws, b"PS C:")
        assert FakePTY.made[-1] is fake and fake.size == (90, 30)
        assert f"SP_TERMINAL={s['id']}\0" in fake.env and "TERM=xterm-256color\0" in fake.env
        # Its command, typed once, as built: no bash wrapping on Windows.
        assert b"npm run dev\r" in _until(ws, b"npm run dev\r")
        ws.send_text(json.dumps({"type": "resize", "cols": 99999, "rows": 0}))
        assert b"[size 1000x1]" in _until(ws, b"[size")
        ws.send_text(json.dumps({"type": "input", "data": "echo \u2713\r"}))
        assert "echo \u2713".encode() in _until(ws, "\u2713".encode())
        assert c.post(f"/api/terminal/sessions/{s['id']}/type", json={"text": "typed", "enter": True}).status_code == 200
        assert b"typed\r" in _until(ws, b"typed\r")
        row = _row(c, s["id"])
        assert row["state"] in ("working", "running", "shell") and row["program"]
        # No server-side history for a plain terminal: the page keeps it.
        assert c.post(f"/api/terminal/sessions/{s['id']}/capture", json={}).status_code == 409
        assert c.get(f"/api/terminal/sessions/{s['id']}/pos").status_code == 409
        got = c.post(f"/api/terminal/sessions/{s['id']}/sleep", json={}).json()["session"]
        assert got["state"] == "asleep" and got["wake"] == "npm run dev"
        # The shell and its tree are gone.
        fake.proc.wait(timeout=10)
    from starlette.websockets import WebSocketDisconnect
    with pytest.raises(WebSocketDisconnect) as refused:
        with c.websocket_connect(f"/ws/terminal/{s['id']}?token={tok}") as ws:
            ws.receive_bytes()
    assert refused.value.code == 4000 and refused.value.reason == "asleep"
    assert FakePTY.made[-1] is fake
    assert c.get("/api/terminal/restore").json()["needed"] == 0
    woke = c.post(f"/api/terminal/sessions/{s['id']}/wake", json={}).json()["session"]
    # Its shell is back at once, not when a view comes (before: `ended` until then).
    assert woke["state"] not in ("ended", "asleep") and not woke["asleep"]
    second = FakePTY.made[-1]
    assert second is not fake
    with c.websocket_connect(f"/ws/terminal/{s['id']}?token={tok}") as ws:
        assert b"PS C:" in _until(ws, b"PS C:")
        assert b"npm run dev\r" in _until(ws, b"npm run dev\r")
        ws.send_text(json.dumps({"type": "input", "data": "exit\r"}))
        with pytest.raises(WebSocketDisconnect) as e:
            while True:
                ws.receive_bytes()
        assert e.value.code == 4000
    assert second.proc.poll() is not None
    c.post(f"/api/terminal/sessions/{s['id']}/close", json={})
    assert c.get("/api/terminal/sessions").json()["sessions"] == []


def test_a_shell_that_does_not_start_closes_the_socket_with_why(plain, monkeypatch) -> None:
    c, root, _ = plain

    def fail(*_a, **_k):
        raise OSError("no such shell")
    monkeypatch.setattr(terminal, "open_pty", fail)
    tok = c.get("/api/terminal/state").json()["token"]
    # Opening: a 500 that says why, and no terminal left behind.
    r = c.post("/api/terminal/sessions", json={"kind": "shell", "project": "alpha"})
    assert r.status_code == 500 and "no such shell" in r.json()["detail"]
    assert c.get("/api/terminal/sessions").json()["sessions"] == []
    # A terminal whose shell is gone (the server restarted), opened in a view:
    # the socket closes with why.
    sid = termlib.open_session(root, {"terminal.keep": "plain"}, kind="shell", project="alpha", cwd="")["id"]
    assert _row(c, sid)["state"] == "ended"
    from starlette.websockets import WebSocketDisconnect
    with pytest.raises(WebSocketDisconnect) as e:
        with c.websocket_connect(f"/ws/terminal/{sid}?token={tok}") as ws:
            ws.receive_bytes()
    assert e.value.code == 4500 and "no such shell" in e.value.reason


@pytest.mark.skipif(os.name == "nt", reason="a Unix pty (the Windows one: tests/test_conpty.py)")
def test_a_plain_terminal_sleeps_and_wakes_running_its_command_again(plain) -> None:
    """What every Windows terminal is, on this system's own pty: a server
    sleeps, and wakes typing its command again (before, a woken plain
    terminal kept `typed` from its first life and came back empty)."""
    c, _, _ = plain
    tok = c.get("/api/terminal/state").json()["token"]
    s = c.post("/api/terminal/sessions", json={"kind": "shell", "project": "alpha", "role": "server",
                                              "command": "echo up-$((6*7))", "label": "web"}).json()["session"]
    assert s["backend"] == "plain"
    with c.websocket_connect(f"/ws/terminal/{s['id']}?token={tok}") as ws:
        assert b"up-42" in _until(ws, b"up-42")
        assert c.post(f"/api/terminal/sessions/{s['id']}/sleep", json={}).json()["session"]["state"] == "asleep"
    assert c.get("/api/terminal/restore").json()["needed"] == 0
    c.post(f"/api/terminal/sessions/{s['id']}/wake", json={})
    with c.websocket_connect(f"/ws/terminal/{s['id']}?token={tok}") as ws:
        assert b"up-42" in _until(ws, b"up-42")
    # A plain shell wakes empty: its one-off command is not typed again.
    sh = c.post("/api/terminal/sessions", json={"kind": "shell", "project": "alpha",
                                               "command": "echo once-$((2*3))"}).json()["session"]
    with c.websocket_connect(f"/ws/terminal/{sh['id']}?token={tok}") as ws:
        assert b"once-6" in _until(ws, b"once-6")
    c.post(f"/api/terminal/sessions/{sh['id']}/sleep", json={})
    c.post(f"/api/terminal/sessions/{sh['id']}/wake", json={})
    with c.websocket_connect(f"/ws/terminal/{sh['id']}?token={tok}") as ws:
        ws.send_text(json.dumps({"type": "input", "data": "echo mark-$((3+4))\r"}))
        seen = _until(ws, b"mark-7")
        assert b"mark-7" in seen and b"once-6" not in seen
    for sid in (s["id"], sh["id"]):
        c.post(f"/api/terminal/sessions/{sid}/close", json={})


@pytest.mark.skipif(os.name == "nt", reason="a Unix pty (the Windows one: tests/test_conpty.py)")
def test_a_plain_terminal_runs_from_the_moment_it_opens_with_no_view(plain, monkeypatch) -> None:
    """Every terminal on Windows. Opened through the API (as the window's
    suite does, as Start on a task does), a plain terminal's shell starts at
    once and runs its command with nobody looking: before, it listed as
    `ended` until a view attached, and the window showed its "ended" card
    instead of the screen. Woken, the same."""
    c, _, work = plain
    # The first view must replay the program's output even if the shell
    # never echoes its input. Keep the echo off to exercise that case.
    shell = work / "bash"
    shell.write_text("#!/bin/sh\nstty -echo\nexec /bin/sh -i\n", encoding="utf-8")
    shell.chmod(0o755)
    monkeypatch.setenv("SHELL", str(shell))
    tok = c.get("/api/terminal/state").json()["token"]
    s = c.post("/api/terminal/sessions", json={"kind": "shell", "project": "alpha", "role": "server",
                                              "command": "echo booted-$((6*7)); echo ran-$((6*7)) > ran.txt",
                                              "label": "web"}).json()["session"]
    assert s["backend"] == "plain"
    assert _row(c, s["id"])["state"] != "ended"
    end = time.time() + 8
    while not (work / "ran.txt").exists() and time.time() < end:
        time.sleep(0.1)
    assert (work / "ran.txt").read_text().strip() == "ran-42"
    assert _row(c, s["id"])["typed"] is True
    # The first view gets what was printed before it came, and the shell is the same one.
    with c.websocket_connect(f"/ws/terminal/{s['id']}?token={tok}") as ws:
        assert b"booted-42" in _until(ws, b"booted-42")
        ws.send_text(json.dumps({"type": "input", "data": "echo seen-$((3+4))\r"}))
        assert b"seen-7" in _until(ws, b"seen-7")
    # Asleep, then woken with no view: the server's command runs again at once.
    (work / "ran.txt").unlink()
    assert c.post(f"/api/terminal/sessions/{s['id']}/sleep", json={}).json()["session"]["state"] == "asleep"
    woke = c.post(f"/api/terminal/sessions/{s['id']}/wake", json={}).json()["session"]
    assert woke["state"] not in ("ended", "asleep")
    end = time.time() + 8
    while not (work / "ran.txt").exists() and time.time() < end:
        time.sleep(0.1)
    assert (work / "ran.txt").read_text().strip() == "ran-42"
    # A shell opened by the API with no command is a prompt, not `ended`.
    sh = c.post("/api/terminal/sessions", json={"kind": "shell", "project": "alpha"}).json()["session"]
    # Until the forked child has exec'd the shell, its foreground is still
    # this test's python ("working"): a moment, never `ended`.
    end = time.time() + 5
    while _row(c, sh["id"])["state"] != "shell" and time.time() < end:
        assert _row(c, sh["id"])["state"] != "ended"
        time.sleep(0.05)
    assert _row(c, sh["id"])["state"] == "shell"
    for sid in (s["id"], sh["id"]):
        c.post(f"/api/terminal/sessions/{sid}/close", json={})
    assert c.get("/api/terminal/sessions").json()["sessions"] == []


# ---------------------------------------------------------------------------
# Closing: the console host goes too, and nothing waits on its close
# ---------------------------------------------------------------------------


class HostPTY(FakePTY):
    """A pseudo console with its console host: a process of this test
    started --headless (OpenConsole's role), and a drop that waits — as
    ClosePseudoConsole does — until that host has ended (at most 20 s).
    Not kept in FakePTY.made: only the ConPty holds it, so it is dropped
    where the product drops it. Its processes are in ``made_procs``."""

    dropped: list[int] = []
    made_procs: list[tuple[subprocess.Popen, subprocess.Popen]] = []

    def __init__(self, cols, rows, backend=None):
        super().__init__(cols, rows, backend)
        FakePTY.made.remove(self)
        self.host = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "--headless"])

    def spawn(self, *a, **k):
        ok = super().spawn(*a, **k)
        HostPTY.made_procs.append((self.proc, self.host))
        return ok

    def __del__(self):
        end = time.time() + 20
        while self.host.poll() is None and time.time() < end:
            time.sleep(0.02)
        HostPTY.dropped.append(self.host.pid)


HOSTED = SimpleNamespace(PTY=HostPTY, WinptyError=FakeError, Backend=FAKE.Backend)


@pytest.fixture()
def python_is_a_host(monkeypatch):
    name = os.path.basename(psutil.Process().name()).lower()
    monkeypatch.setattr(conpty, "HOST_NAMES", {name[:-4] if name.endswith(".exe") else name})


@pytest.mark.parametrize("late_host", [False, True])
def test_closing_a_conpty_ends_its_console_host(python_is_a_host, monkeypatch, late_host: bool) -> None:
    if late_host:
        read_hosts = conpty._hosts
        empty_reads = iter([None, None])

        def hosts():
            # The process table may not identify a new host on the first lookup.
            return {} if next(empty_reads, True) is None else read_hosts()

        monkeypatch.setattr(conpty, "_hosts", hosts)
    con = conpty.ConPty(["cmd.exe"], "", 80, 24, {}, module=HOSTED)
    proc, host = HostPTY.made_procs[-1]
    try:
        assert con.host_pid == host.pid
        con.kill()
        host.wait(timeout=10)
        proc.wait(timeout=10)
        assert con.read() == b""
        t0 = time.time()
        con.release()
        assert time.time() - t0 < 0.5
    finally:
        for child in (proc, host):
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)
        con.release()


def test_a_close_that_waits_holds_only_its_own_thread(python_is_a_host) -> None:
    con = conpty.ConPty(["cmd.exe"], "", 80, 24, {}, module=HOSTED)
    proc, host = HostPTY.made_procs[-1]
    t0 = time.time()
    con.release()          # the host still runs: the drop waits, the caller does not
    assert time.time() - t0 < 0.5
    assert host.pid not in HostPTY.dropped
    host.kill()
    end = time.time() + 10
    while host.pid not in HostPTY.dropped and time.time() < end:
        time.sleep(0.05)
    assert host.pid in HostPTY.dropped
    proc.kill()
    proc.wait()


def test_closing_twenty_windows_terminals_never_stalls_the_server(plain, monkeypatch, python_is_a_host) -> None:
    """The Windows bench closed 20 terminals and the server answered nothing
    for an hour: a pseudo console's close waited for its host on the event loop."""
    c, _, _ = plain
    allow_drop = threading.Event()
    drops: queue.Queue[tuple[int, bool]] = queue.Queue()
    caller = threading.local()
    release = conpty.ConPty.release

    def mark_release(self):
        caller.releasing = True
        try:
            release(self)
        finally:
            caller.releasing = False

    class WaitingPTY(HostPTY):
        def __del__(self):
            inline = getattr(caller, "releasing", False)
            drops.put((self.host.pid, inline))
            # Report an inline drop without hanging the request on the fixture.
            if not inline:
                allow_drop.wait()

    module = SimpleNamespace(PTY=WaitingPTY, WinptyError=FakeError, Backend=FAKE.Backend)
    monkeypatch.setattr(conpty.ConPty, "release", mark_release)
    monkeypatch.setattr(termlib, "WINDOWS", True)
    monkeypatch.setattr(termlib, "windows_shell", lambda *a, **k: [r"C:\pwsh\pwsh.exe", "-NoLogo"])
    monkeypatch.setattr(terminal, "open_pty", lambda sid, argv, cwd, cols, rows, env:
                        terminal.WinPtySession(sid, argv, cwd, cols, rows, env, module=module))

    def close_and_list(sid):
        assert c.post(f"/api/terminal/sessions/{sid}/close", json={}).status_code == 200
        listed = c.get("/api/terminal/sessions")
        assert listed.status_code == 200
        return listed.json()["sessions"]

    HostPTY.made_procs.clear()
    with ThreadPoolExecutor(max_workers=1) as client_thread:
        try:
            ids = [c.post("/api/terminal/sessions", json={"kind": "shell", "project": "alpha"}).json()["session"]["id"]
                   for _ in range(20)]
            procs = list(HostPTY.made_procs)
            assert len(procs) == 20
            for sid in ids:
                # If the server waits for a drop, release the fake in finally
                # before joining the client thread.
                try:
                    remaining = client_thread.submit(close_and_list, sid).result(timeout=15)
                except TimeoutError:
                    pytest.fail(f"close or list stalled while dropping terminal {sid}")
            assert remaining == []
            for proc, host in procs:
                host.wait(timeout=10)
                proc.wait(timeout=10)
            assert dict(drops.get(timeout=10) for _ in procs) == {
                host.pid: False for _, host in procs
            }
        finally:
            allow_drop.set()
            for proc, host in HostPTY.made_procs:
                for p in (proc, host):
                    if p.poll() is None:
                        p.kill()
                        p.wait()


def test_windows_limit_reads_one_process_snapshot_for_a_plain_terminal(plain, monkeypatch):
    c, _, _ = plain
    monkeypatch.setattr(termlib, "WINDOWS", True)
    monkeypatch.setattr(terminal, "open_pty", lambda sid, argv, cwd, cols, rows, env:
                        terminal.WinPtySession(sid, argv, cwd, cols, rows, env, module=FAKE))
    sid = c.post("/api/terminal/sessions", json={"kind": "shell", "project": "alpha"}).json()["session"]["id"]
    scans = 0
    snapshot = psutil._ppid_map  # Same platform-specific entry point as _process_parents.

    def counted():
        nonlocal scans
        scans += 1
        return snapshot()

    monkeypatch.setattr(psutil, "_ppid_map", counted)
    result = c.get("/api/terminal/limit")
    assert result.status_code == 200
    assert any(row["id"] == sid for row in result.json()["sessions"])
    assert scans == 1


def test_windows_usage_walks_a_plain_terminal_from_the_pid_the_server_holds(plain, monkeypatch):
    """No tmux on Windows: a tab's tree starts from the pid of the pty the
    server holds, read from psutil's one-call table. Invented children."""
    c, _, _ = plain
    monkeypatch.setattr(termlib, "WINDOWS", True)
    monkeypatch.setattr(terminal, "open_pty", lambda sid, argv, cwd, cols, rows, env:
                        terminal.WinPtySession(sid, argv, cwd, cols, rows, env, module=FAKE))
    sid = c.post("/api/terminal/sessions", json={"kind": "shell", "project": "alpha"}).json()["session"]["id"]
    shell = c.app.state.terminal_hub.plain_pids()[sid]
    child, grandchild, ended = 9_000_001, 9_000_002, 9_000_003
    rss = {shell: 100, child: 40, grandchild: 2}
    real = psutil.Process

    class Process(real):
        """The invented children exist only here; the shell is real but for its RSS."""

        def __init__(self, pid=None):
            if pid in (child, grandchild):
                self._pid, self._ident = pid, (pid, float(pid))
                return
            super().__init__(pid)

        def memory_info(self):
            return SimpleNamespace(rss=rss[self.pid]) if self.pid in rss else super().memory_info()

        def name(self):
            return "python.exe" if self.pid in (child, grandchild) else super().name()

        def create_time(self):
            return float(self.pid) if self.pid in (child, grandchild) else super().create_time()

    raw_table = getattr(psutil, "_ppid_map")()  # noqa: B009 — private, unknown to the type stubs
    # On Windows a venv's Scripts\python.exe is a launcher stub that spawns the real
    # python.exe child under `shell`: replace any real descendants of `shell` with the
    # invented tree while keeping `shell` itself in the snapshot.
    real_descendants: set[int] = set()
    frontier = {shell}
    while frontier:
        nxt = {pid for pid, ppid in raw_table.items() if ppid in frontier and pid != shell and pid not in real_descendants}
        real_descendants |= nxt
        frontier = nxt
    table = {pid: ppid for pid, ppid in raw_table.items() if pid not in real_descendants}
    scans = 0

    def snapshot():
        nonlocal scans
        scans += 1
        return {**table, child: shell, grandchild: child}

    scan = {shell: 0.25, child: 3.0, grandchild: 1.0, ended: 20.0}
    if (running := getattr(c.app.state, "monitor", None)) is not None:
        running.stop()
    c.app.state.monitor = SimpleNamespace(process_cpu=lambda: (scan, 50.0), server_memory=lambda: None,
                                          stop=lambda *_, **__: None)
    monkeypatch.setattr(psutil, "_ppid_map", snapshot)
    monkeypatch.setattr(psutil, "Process", Process)
    reply = c.get("/api/terminal/usage")
    assert reply.status_code == 200, reply.text
    (row,) = [row for row in reply.json()["sessions"] if row["id"] == sid]
    assert (row["memory_bytes"], row["cpu_pct"], row["procs_n"]) == (142, 4.25, 3)
    assert reply.json()["cpu_measured_at"] == 50.0
    assert scans == 1


def test_reconnected_plain_terminal_returns_resources_after_close(plain):
    import asyncio
    import gc

    import psutil

    client, _, _ = plain
    token = client.get("/api/terminal/state").json()["token"]
    process = psutil.Process()
    descriptors = process.num_handles if os.name == "nt" else process.num_fds

    async def tasks():
        return len(asyncio.all_tasks())

    def counts():
        gc.collect()
        return (sum(t.name.startswith("pty_") for t in threading.enumerate()),
                descriptors(), client.portal.call(tasks))

    def cycle():
        response = client.post("/api/terminal/sessions", json={"kind": "shell", "project": "alpha"})
        assert response.is_success, response.text
        sid = response.json()["session"]["id"]
        try:
            for visit in range(2):
                with client.websocket_connect(f"/ws/terminal/{sid}?token={token}") as ws:
                    command = f"echo budget-round-{visit}\r"
                    ws.send_text(json.dumps({"type": "input", "data": command, "typed": True}))
                    assert f"budget-round-{visit}".encode() in _until(ws, f"budget-round-{visit}".encode())
        finally:
            assert client.post(f"/api/terminal/sessions/{sid}/close", json={}).is_success

    before_readers = sum(t.name.startswith("pty_") for t in threading.enumerate())
    cycle()
    _, warm_descriptors, warm_tasks = counts()
    baseline = before_readers, warm_descriptors, warm_tasks
    for _ in range(4):
        cycle()
    deadline = time.monotonic() + 5
    while True:
        current = counts()
        if all(now <= start for now, start in zip(current, baseline, strict=True)):
            break
        assert time.monotonic() < deadline, (current, baseline)
        time.sleep(0.02)
