"""What changes on Windows, checked on any system: the lock, the hook and MCP lines."""

from __future__ import annotations

import errno
import os
import time
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend import setup_commands
from backend import file_safety
from backend.routers import setup


class FakeMsvcrt:
    """msvcrt.locking as Windows answers it: one holder per byte range."""
    LK_NBLCK, LK_UNLCK = 2, 0

    def __init__(self) -> None:
        self.held: set[int] = set()
        self.calls: list[tuple[int, int]] = []

    def locking(self, fd: int, mode: int, nbytes: int) -> None:
        self.calls.append((mode, nbytes))
        if mode == self.LK_NBLCK:
            if self.held:
                raise OSError(errno.EACCES, "locked")
            self.held.add(fd)
        else:
            self.held.discard(fd)


def test_state_lock_names_match_and_contend_on_the_same_sidecar(tmp_path: Path) -> None:
    """The common sidecar applies once all writers using the legacy name have stopped."""
    from backend import hookshared, msgledger, pingstate

    pingstate.enroll(tmp_path, "cc-lock", enabled=True)
    ping = pingstate.state_path(tmp_path, "cc-lock")
    settings = tmp_path / "settings.json"
    capture = tmp_path / "meta.json"
    with file_safety.acquire_flock(file_safety.lock_path(settings)), hookshared.locked(capture) as held:
        assert held
    with msgledger.editing(tmp_path):
        pass
    with hookshared.locked(ping) as held:
        assert held
        with pytest.raises(TimeoutError, match="keep-alive state is busy"):
            with pingstate.edit(ping, timeout=0):
                pass

    assert set(tmp_path.rglob("*.lock")) == {
        file_safety.lock_path(path) for path in (settings, capture, ping)
    } | {tmp_path / msgledger.messagedb.RESTORE_LOCK}


def test_the_lock_uses_msvcrt_where_there_is_no_fcntl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeMsvcrt()
    from backend import hookshared
    monkeypatch.setattr(hookshared, "fcntl", None)
    monkeypatch.setattr(hookshared, "msvcrt", fake)
    p = tmp_path / "x.lock"
    with file_safety.acquire_flock(p) as fh:
        fh.write("a")
        with pytest.raises(file_safety.FileSafetyError):
            with file_safety.acquire_flock(p, timeout_s=0.05):
                pass
    assert fake.held == set() and (fake.LK_NBLCK, 1) in fake.calls
    assert p.read_text() == "a"


@pytest.mark.parametrize("consumer", ["server", "hook", "messages", "ping"])
def test_windows_file_lock_retries_with_a_bounded_wait(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                       consumer: str) -> None:
    from backend import hookshared, msgledger, pingstate

    # A retry must still visit its deadline if the Windows sleep timer never wakes.
    monkeypatch.setattr(hookshared, "fcntl", None)
    monkeypatch.setattr(hookshared, "msvcrt", FakeMsvcrt())
    attempts = iter([False, True])
    monkeypatch.setattr(hookshared, "try_lock", lambda _fh: next(attempts))

    def waitable_timer_never_wakes(_seconds: float) -> None:
        pytest.fail("Windows file-lock retry entered the unbounded sleep timer")

    monkeypatch.setattr(hookshared, "time", SimpleNamespace(
        monotonic=time.monotonic, sleep=waitable_timer_never_wakes,
    ))
    locks = {
        "server": lambda: file_safety.acquire_flock(tmp_path / "terminal-sessions.json.lock"),
        "hook": lambda: hookshared.locked(tmp_path / "chat.md"),
        "messages": lambda: msgledger.hook_restore_lock(tmp_path, timeout=msgledger.HOOK_CLAIM_TIMEOUT_S),
        "ping": lambda: pingstate.edit(tmp_path / "cc-lock.json"),
    }
    with locks[consumer]():
        assert list(attempts) == []


def test_all_windows_install_paths_pin_the_safe_conpty_version() -> None:
    backend = Path(__file__).resolve().parents[1]
    expected = 'pywinpty==3.1.0 ; sys_platform == "win32"'
    for filename in ("requirements.lock", "requirements.txt"):
        requirements = (backend / filename).read_text(encoding="utf-8").splitlines()
        assert [line for line in requirements if line.startswith("pywinpty")] == [expected]

    config = tomllib.loads((backend / "pyproject.toml").read_text(encoding="utf-8"))
    assert [req for req in config["project"]["dependencies"] if req.startswith("pywinpty")] == [expected]


def test_windows_hook_and_mcp_lines(monkeypatch: pytest.MonkeyPatch) -> None:
    # Not os.name: on Python 3.11 a Path made while os.name says "nt" is a WindowsPath, which POSIX cannot make.
    monkeypatch.setattr(setup_commands, "_windows", lambda: True)
    assert setup_commands._venv_python().parts[-2:] == ("Scripts", "python.exe")
    cmd = setup_commands.hook_command("alpha", Path("/data"))
    assert not cmd.startswith("python3 ")
    line = setup._codex_notify_line(Path("C:\\Users\\n\\data"))
    # TOML reads the backslashes back as they were written.
    assert tomllib.loads(line)["notify"][-1] == "C:\\Users\\n\\data"


def test_linux_and_macos_lines_stay_as_they_were() -> None:
    if os.name == "nt":
        pytest.skip("POSIX lines")
    assert setup_commands.hook_command("alpha", Path("/data")).startswith('python3 "')
    assert tomllib.loads(setup._codex_notify_line(Path("/d x")))["notify"][0] == "python3"
