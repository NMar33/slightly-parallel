"""Start at login and the shortcut (backend/autostart.py), each system's way,
written into a temporary home: never the real login or desktop."""

from __future__ import annotations

import os
import plistlib
import shlex
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import autostart

PY = "/usr/bin/python3"
# The Linux entries are written on Linux only: a Windows path holds
# backslashes (escaped in an Exec line) and no file there is executable.
posix = pytest.mark.skipif(os.name == "nt", reason="Linux entries are written on Linux")


@pytest.fixture(autouse=True)
def _no_desktop_trust(monkeypatch) -> None:
    # `gio set … metadata::trusted` writes the developer's real gvfs metadata.
    monkeypatch.setattr(autostart, "_trust", lambda path: None)


@pytest.fixture()
def where(tmp_path: Path, monkeypatch) -> tuple[Path, Path]:
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("APPDATA", str(tmp_path / "home" / "AppData" / "Roaming"))
    root = tmp_path / "my apps" / "slightly-parallel"     # a space, as on the author's machine
    root.mkdir(parents=True)
    return root, tmp_path / "home"


@posix
def test_linux_starts_it_at_login_and_turns_it_off_again(where) -> None:
    root, home = where
    written = autostart.enable(root, "autostart", home=home, plat="linux", python=PY)
    entry = home / ".config" / "autostart" / "slightly-parallel.desktop"
    assert written == [str(entry)]
    text = entry.read_text(encoding="utf-8")
    assert f'Exec="{PY}" "{root / "sp.py"}" up' in text and "Hidden" not in text
    assert autostart.status(root)["autostart"]["on"] is True
    assert autostart.disable(root, "autostart") == [str(entry)]
    assert not entry.exists() and autostart.status(root)["autostart"]["on"] is False


@posix
def test_linux_shortcut_goes_to_the_menu_and_the_desktop_by_its_own_name(where) -> None:
    root, home = where
    desk = home / "Рабочий стол"
    desk.mkdir(parents=True)
    (home / ".config").mkdir(parents=True)
    (home / ".config" / "user-dirs.dirs").write_text('XDG_DESKTOP_DIR="$HOME/Рабочий стол"\n', encoding="utf-8")
    written = autostart.enable(root, "shortcut", home=home, plat="linux", python=PY)
    assert written == [str(home / ".local/share/applications/slightly-parallel.desktop"),
                       str(desk / "slightly-parallel.desktop")]
    assert "sp.py\" open" in Path(written[1]).read_text(encoding="utf-8")
    assert Path(written[1]).stat().st_mode & 0o100


def test_a_desktop_entry_escapes_what_the_specification_says() -> None:
    assert autostart._desktop_arg('/a b/$x"y') == r'"/a b/\\$x\\"y"'


def test_mac_launcher_quotes_paths_as_shell_arguments(where) -> None:
    _, home = where
    root = home / 'space $cash `tick` \\ "quote" %U'
    python = str(root / "python")
    app = home / "test.app"
    autostart._mac_app(app, root, python)
    script = (app / "Contents" / "MacOS" / "open-slightly-parallel").read_text(encoding="utf-8")
    assert shlex.split(script.splitlines()[1]) == ["cd", str(root), "&&", "exec", python, str(root / "sp.py"), "open"]


def test_mac_writes_a_launch_agent_and_an_app(where) -> None:
    root, home = where
    (agent,) = autostart.enable(root, "autostart", home=home, plat="darwin", python=PY)
    plist = plistlib.loads(Path(agent).read_bytes())
    assert plist["ProgramArguments"] == [PY, str(root / "sp.py"), "up"] and plist["RunAtLoad"] is True
    assert plist["AbandonProcessGroup"] is True    # sp.py up returns; the server stays
    (app,) = autostart.enable(root, "shortcut", home=home, plat="darwin", python=PY)
    assert app.endswith("Slightly Parallel.app")
    assert "open" in (Path(app) / "Contents" / "MacOS" / "open-slightly-parallel").read_text(encoding="utf-8")
    assert autostart.disable(root, "shortcut") == [app] and not Path(app).exists()


def test_windows_writes_a_startup_command_and_a_shortcut_script(where) -> None:
    root, home = where
    (cmd,) = autostart.enable(root, "autostart", home=home, plat="win32", python=PY)
    assert Path(cmd).parent.name == "Startup" and "sp.py\" up" in Path(cmd).read_text(encoding="utf-8")
    script = autostart.windows_shortcut_script(root, "C:\\Py\\python.exe", "Desktop")
    assert "GetFolderPath('Desktop')" in script and "open'" in script and "favicon.ico" in script


def test_turning_off_removes_only_what_it_wrote(where) -> None:
    root, home = where
    mine = home / ".config" / "autostart" / "other-app.desktop"
    mine.parent.mkdir(parents=True)
    mine.write_text("[Desktop Entry]\n", encoding="utf-8")
    autostart.enable(root, "autostart", home=home, plat="linux", python=PY)
    autostart.disable(root, "autostart")
    assert mine.exists()


def test_setup_switches_it_and_a_test_server_refuses(client: TestClient, monkeypatch) -> None:
    c = client
    if True:
        info = c.get("/api/setup/info").json()["computer"]
        assert info["autostart"]["on"] is False and info["shortcut"]["on"] is False
        got = c.post("/api/setup/computer", json={"autostart": True}).json()["computer"]
        assert got["autostart"]["on"] is True
        assert c.post("/api/setup/computer", json={"autostart": False}).json()["computer"]["autostart"]["on"] is False
        from backend.routers import setup as setup_router
        monkeypatch.setenv("SP_SANDBOX", "1")
        monkeypatch.setattr(setup_router, "AUTOSTART_HOME", None)   # the real home: refused
        r = c.post("/api/setup/computer", json={"autostart": True})
        assert r.status_code == 409 and "SP_SANDBOX" in r.json()["detail"]


def test_integrate_turns_them_on_when_ticked_and_never_off(client: TestClient, tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    body = {"project_code": "proj", "project_dir": str(proj), "write_claude_hooks": False, "autostart": True}
    preview = client.post("/api/setup/integrate", json={**body, "dry_run": True}).json()["results"]
    assert {"file": "start at login", "action": "would turn on", "content": ""} in preview
    rows = client.post("/api/setup/integrate", json=body).json()["results"]
    assert any(r["action"] == "start at login" for r in rows)
    # Integrating again with the box clear leaves it on: Settings turns it off.
    client.post("/api/setup/integrate", json={**body, "autostart": False})
    assert client.get("/api/setup/info").json()["computer"]["autostart"]["on"] is True


def test_empty_autostart_record_is_ignored(where, monkeypatch) -> None:
    root, _ = where
    monkeypatch.chdir(root)
    (root / ".sp").mkdir()
    (root / ".sp" / "autostart.json").write_text('{"autostart":[""]}', encoding="utf-8")
    assert autostart.status(root)["autostart"] == {"on": False, "paths": []}
    assert autostart.disable(root, "autostart") == []


@pytest.mark.parametrize("contents", [b"{", b"[]", b'{"shortcut":"unknown"}', b'{"autostart":[17],"shortcut":[]}', b"\xff"])
def test_an_unreadable_record_refuses_switches_before_changing_files(where, contents: bytes) -> None:
    root, home = where
    (shortcut,) = autostart.enable(root, "shortcut", home=home, plat="darwin", python=PY)
    record = root / ".sp" / "autostart.json"
    original = record.read_bytes()
    record.write_bytes(contents)

    with pytest.raises(OSError, match="cannot read the autostart record"):
        autostart.enable(root, "autostart", home=home, plat="darwin", python=PY)
    with pytest.raises(OSError, match="cannot read the autostart record"):
        autostart.disable(root, "shortcut")
    assert record.read_bytes() == contents
    assert not (home / "Library" / "LaunchAgents").exists()
    assert Path(shortcut).is_dir()

    record.write_bytes(original)
    assert autostart.disable(root, "shortcut") == [shortcut]


@pytest.mark.parametrize("phase", ["before_record", "before_launcher"])
@pytest.mark.parametrize("next_action", ["enable_again", "disable"])
def test_autostart_can_recover_after_kill_mid_enable(
    where, tmp_path: Path, phase: str, next_action: str,
) -> None:
    root, home = where
    (shortcut,) = autostart.enable(root, "shortcut", home=home, plat="darwin", python=PY)
    record = root / ".sp" / "autostart.json"
    old_record = record.read_bytes()
    launcher = home / "Library" / "LaunchAgents" / f"{autostart.LABEL}.plist"
    ready = tmp_path / "autostart-stage"
    code = """
import sys
from pathlib import Path

from backend import autostart

root, home, ready, python, phase = sys.argv[1:]
replace = autostart.os.replace
write_bytes = Path.write_bytes


def stop():
    Path(ready).touch()
    sys.stdin.buffer.read()
    raise AssertionError("interrupted autostart enable was released")


def pause_record(source, target):
    if Path(target) == Path(root) / ".sp" / "autostart.json":
        stop()
    replace(source, target)


def pause_launcher(source, target):
    if Path(target).name == f"{autostart.LABEL}.plist":
        stop()
    replace(source, target)


if phase == "before_record":
    autostart.os.replace = pause_record
else:
    autostart.os.replace = pause_launcher
autostart.enable(Path(root), "autostart", home=Path(home), plat="darwin", python=python)
"""
    command = [sys.executable, "-c", code, str(root), str(home), str(ready), PY, phase]
    with subprocess.Popen(command, cwd=Path(__file__).resolve().parents[1], stdin=subprocess.PIPE) as child:
        try:
            deadline = time.monotonic() + 15
            while not ready.exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ready.exists(), child.poll()
        finally:
            child.kill()
            child.communicate(timeout=10)

    if phase == "before_record":
        assert record.read_bytes() == old_record and not launcher.exists()
    else:
        assert not launcher.exists()
        assert autostart.status(root)["autostart"] == {"on": False, "paths": [str(launcher)]}
    if next_action == "enable_again":
        assert autostart.enable(root, "autostart", home=home, plat="darwin", python=PY) == [str(launcher)]
        assert autostart.status(root)["autostart"] == {"on": True, "paths": [str(launcher)]}
    autostart.disable(root, "autostart")
    assert not launcher.exists()
    assert autostart.status(root)["shortcut"] == {"on": True, "paths": [shortcut]}


def test_parallel_autostart_and_shortcut_enables_preserve_both_kinds(where) -> None:
    from concurrent.futures import ThreadPoolExecutor

    root, home = where
    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(autostart.enable, root, "autostart", home=home, plat="darwin", python=PY)
        f2 = pool.submit(autostart.enable, root, "shortcut", home=home, plat="darwin", python=PY)
        p1, p2 = f1.result(timeout=15), f2.result(timeout=15)
    st = autostart.status(root)
    assert st["autostart"] == {"on": True, "paths": p1}
    assert st["shortcut"] == {"on": True, "paths": p2}


def test_interrupted_mac_app_swap_stays_reported_and_disable_cleans_prev_and_stage(
    where, tmp_path: Path,
) -> None:
    root, home = where
    (app_str,) = autostart.enable(root, "shortcut", home=home, plat="darwin", python=PY)
    app = Path(app_str)
    ready = tmp_path / "mac-app-swapped-to-prev"
    code = """
import sys
from pathlib import Path

from backend import autostart

root, home, ready, python = sys.argv[1:]
real_replace = autostart.replace_file


def stop_after_prev(source, target):
    if Path(target).name == f"{autostart.NAME}.app" and ".sp-stage-" in Path(source).name:
        Path(ready).touch()
        sys.stdin.buffer.read()
        raise AssertionError("interrupted mac app swap was released")
    return real_replace(source, target)


autostart.replace_file = stop_after_prev
autostart.enable(Path(root), "shortcut", home=Path(home), plat="darwin", python=python)
"""
    argv = [sys.executable, "-c", code, str(root), str(home), str(ready), PY]
    with subprocess.Popen(argv, cwd=Path(__file__).resolve().parents[1], stdin=subprocess.PIPE) as child:
        try:
            deadline = time.monotonic() + 15
            while not ready.exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ready.exists() and child.poll() is None
        finally:
            child.kill()
            child.communicate(timeout=10)

    assert not app.exists()
    assert app.with_name(f".{app.name}.sp-prev").is_dir()
    assert autostart.status(root)["shortcut"] == {"on": True, "paths": [app_str]}
    assert autostart.disable(root, "shortcut") == [app_str]
    assert autostart.status(root)["shortcut"] == {"on": False, "paths": []}
    assert list(app.parent.iterdir()) == []


def test_autostart_record_is_replaced_atomically(where, monkeypatch) -> None:
    root, home = where
    autostart.enable(root, "shortcut", home=home, plat="darwin", python=PY)
    record = root / ".sp" / "autostart.json"
    original = record.read_bytes()

    def refuse_replace(source, target):
        assert Path(target) == record and Path(source).parent == record.parent
        assert record.read_bytes() == original
        raise OSError("record replace failed")

    monkeypatch.setattr(autostart.os, "replace", refuse_replace)
    with pytest.raises(OSError, match="record replace failed"):
        autostart.enable(root, "autostart", home=home, plat="darwin", python=PY)
    assert record.read_bytes() == original
    assert [p for p in record.parent.iterdir() if p.suffix == ".tmp"] == []
