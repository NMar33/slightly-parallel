"""The server process hands the interpreter over every 0.5 ms (server.SERVER_SWITCH_INTERVAL_S);
importing the module, as tests and helpers do, changes nothing."""

import subprocess
import sys
from pathlib import Path

from backend import server


def test_the_server_sets_its_switch_interval_when_it_builds_its_app(monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    before = sys.getswitchinterval()
    monkeypatch.setattr(server, "_app", None)
    monkeypatch.setattr(server, "create_app", lambda **_kwargs: "app")
    monkeypatch.delenv("SP_SWITCH_INTERVAL_S", raising=False)
    try:
        assert server.app == "app"
        assert sys.getswitchinterval() == server.SERVER_SWITCH_INTERVAL_S
    finally:
        sys.setswitchinterval(before)


def test_importing_the_server_keeps_the_interpreter_default() -> None:
    # A fresh interpreter: another test of this worker may have asked for
    # server.app already, which sets it in this process.
    got = subprocess.run(
        [sys.executable, "-c", "import sys; d = sys.getswitchinterval(); import backend.server; "
         "print(d == sys.getswitchinterval())"],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=120, check=True,
    )
    assert got.stdout.strip() == "True"


def test_the_override_is_read_and_a_bad_one_ignored(monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("SP_SWITCH_INTERVAL_S", "0.001")
    assert server._server_switch_interval() == 0.001
    for bad in ("x", "0", "-1", "5"):
        monkeypatch.setenv("SP_SWITCH_INTERVAL_S", bad)
        assert server._server_switch_interval() == server.SERVER_SWITCH_INTERVAL_S


def test_only_linux_gets_the_short_interval_and_the_override_wins_everywhere(monkeypatch) -> None:
    """Measured on Linux only: macOS and Windows keep Python's default."""
    monkeypatch.delenv("SP_SWITCH_INTERVAL_S", raising=False)
    for platform, expected in (("linux", server.SERVER_SWITCH_INTERVAL_S), ("darwin", 0.005), ("win32", 0.005)):
        monkeypatch.setattr(sys, "platform", platform)
        assert server._server_switch_interval() == expected
        monkeypatch.setenv("SP_SWITCH_INTERVAL_S", "0.002")
        assert server._server_switch_interval() == 0.002
        monkeypatch.delenv("SP_SWITCH_INTERVAL_S")
