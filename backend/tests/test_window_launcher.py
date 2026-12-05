"""`sp.py window`: the menu entry, and whether Chromium's sandbox can start here."""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path, PurePosixPath

import pytest

from backend import autostart

ROOT = Path(__file__).resolve().parents[2]


def _sp():
    spec = importlib.util.spec_from_file_location("sp_launcher", ROOT / "sp.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_menu_entry_runs_the_launcher(tmp_path, monkeypatch) -> None:
    sp = _sp()
    monkeypatch.setattr(sp, "ROOT", PurePosixPath("/opt/slightly-parallel"))
    monkeypatch.setattr(sp, "autostart_module", lambda: autostart)
    text = sp.window_entry("/usr/bin/python3")
    assert "Name=Slightly Parallel Terminal" in text and "Terminal=false" in text
    assert 'Exec="/usr/bin/python3" "/opt/slightly-parallel/sp.py" window' in text.splitlines()
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setattr(sp, "WINDOWS", False)
    monkeypatch.setattr(sp.sys, "platform", "linux")
    sp.cmd_window(["menu"])
    entry = tmp_path / "applications" / sp.WINDOW_ENTRY
    assert entry.read_text(encoding="utf-8") == sp.window_entry(sp.sys.executable)
    sp.cmd_window(["off"])
    assert not entry.exists()


def test_both_desktop_entries_keep_quoted_and_percent_characters(tmp_path, monkeypatch) -> None:
    sp = _sp()
    root = tmp_path / 'space $cash `tick` \\ "quote" %U'
    python = str(root / "python")
    monkeypatch.setattr(sp, "ROOT", root)
    monkeypatch.setattr(sp, "autostart_module", lambda: autostart)

    def exec_arguments(entry):
        # Undo desktop-entry string escapes, then Exec quoting and field codes.
        raw = next(line[5:] for line in entry.splitlines() if line.startswith("Exec="))
        quoted = raw.replace("\\\\", "\\")
        pieces = re.findall(r'"((?:[^"\\]|\\.)*)"|(\S+)', quoted)
        args = [quoted_arg or bare_arg for quoted_arg, bare_arg in pieces]
        assert all("%" not in arg.replace("%%", "") for arg in args)
        return [re.sub(r'\\(["`$\\])', r'\1', arg).replace("%%", "%") for arg in args]

    menu = sp.window_entry(python)
    startup = autostart._desktop_entry(root, python, "up", "Example", hidden=True)
    for entry, command in ((menu, "window"), (startup, "up")):
        arguments = exec_arguments(entry)
        assert arguments == ["/usr/bin/env", "--", python, str(root / "sp.py"), command]


@pytest.mark.skipif(sys.platform != "linux" or shutil.which("gio") is None, reason="requires Linux GIO")
@pytest.mark.parametrize("menu", [False, True])
def test_gio_launch_preserves_executable_and_checkout_names(tmp_path, monkeypatch, menu):
    sp = _sp()
    root = tmp_path / 'literal\\s $cash `tick` "quote" %U'
    root.mkdir()
    python = root / "runner%tag"
    python.symlink_to(sys.executable)
    marker = root / "launched.json"
    (root / "sp.py").write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "Path(__file__).with_name('launched.json').write_text("
        "json.dumps([sys.argv[1:], os.getcwd()]), encoding='utf-8')\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sp, "ROOT", root)
    monkeypatch.setattr(sp, "autostart_module", lambda: autostart)
    body = sp.window_entry(str(python)) if menu else autostart._desktop_entry(
        root, str(python), "up", "Test", hidden=True,
    )
    entry = tmp_path / "test.desktop"
    entry.write_text(body, encoding="utf-8")
    subprocess.run(["gio", "launch", str(entry)], check=True, cwd=tmp_path, timeout=5)
    deadline = time.monotonic() + 5
    while not marker.is_file() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert marker.is_file()
    expected_command = "window" if menu else "up"
    expected_cwd = tmp_path if menu else root
    assert json.loads(marker.read_text(encoding="utf-8")) == [[expected_command], str(expected_cwd)]


def test_the_window_is_electron_in_the_desktop_folder() -> None:
    sp = _sp()
    assert sp.DESKTOP == ROOT / "desktop" and (sp.DESKTOP / "main.js").exists() and (sp.DESKTOP / "preload.js").exists()
    # Electron's own program: npm's launcher is a Node script, and the
    # applications menu starts things without nvm's Node on the PATH.
    assert sp.DESKTOP / "node_modules" / "electron" / "dist" in sp.electron_bin().parents
    assert ".bin" not in sp.electron_bin().parts


def test_a_sandbox_helper_that_is_not_roots_cannot_start_the_sandbox(tmp_path, monkeypatch) -> None:
    sp = _sp()
    monkeypatch.setattr(sp.sys, "platform", "darwin")
    assert sp.sandbox_usable(tmp_path) is True
    monkeypatch.setattr(sp.sys, "platform", "linux")
    restricted = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns")
    if restricted.exists() and restricted.read_text().strip() == "1":
        assert sp.sandbox_usable(tmp_path) is False            # no helper at all
        (tmp_path / "chrome-sandbox").write_text("x")
        assert sp.sandbox_usable(tmp_path) is False            # ours, not root's
    else:
        assert sp.sandbox_usable(tmp_path) is True
