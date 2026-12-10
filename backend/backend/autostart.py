"""Start at login, and a shortcut that opens the app — on Linux, macOS and
Windows, each the way the system does it, without administrator rights.

* **at login**: ``sp.py up`` (the background server, restarted if it falls
  over). Linux: an XDG autostart entry (``~/.config/autostart``), read by
  every desktop session. macOS: a LaunchAgent. Windows: a command file in
  the Startup folder.
* **shortcut**: ``sp.py open`` (starts the server when it is not running,
  then opens the page). Linux: an application entry, in the menu and on the
  desktop. macOS: a small app on the desktop. Windows: a shortcut on the
  desktop and in the Start menu.

Standard library only: ``sp.py`` loads this file by path, before the
backend's own environment exists, and the server imports it for the Setup
and Settings switches. Every file written is listed in ``.sp/autostart.json``
in the app's folder, so turning a thing off removes exactly what turning it
on wrote. Server memory for the Setup text: docs/running.md.
"""

from __future__ import annotations

import json
import os
import plistlib
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

try:
    from .hookshared import locked, replace_file
except ImportError:  # loaded by path (sp.py autostart_module): no package
    import importlib.util as _ilu

    _spec = _ilu.spec_from_file_location("sp_hookshared_for_autostart", Path(__file__).with_name("hookshared.py"))
    assert _spec is not None and _spec.loader is not None
    _hookshared = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_hookshared)
    locked = _hookshared.locked
    replace_file = _hookshared.replace_file

NAME = "Slightly Parallel"
SLUG = "slightly-parallel"
LABEL = "dev.slightly-parallel.server"
KINDS = ("autostart", "shortcut")
DESKTOP_TRUST_TIMEOUT_S = 10
WINDOWS_SHORTCUT_TIMEOUT_S = 30


def platform_key(plat: str | None = None) -> str:
    p = plat or sys.platform
    return "windows" if p.startswith("win") else "mac" if p == "darwin" else "linux"


def launcher_python(root: Path) -> str:
    """The interpreter sp.py last ran with (it writes it on every run): the
    one that made the backend's environment. Else this one."""
    try:
        got = (root / ".sp" / "python").read_text(encoding="utf-8").strip()
        if got and Path(got).exists():
            return got
    except OSError:
        pass
    return sys.executable


def _record_path(root: Path) -> Path:
    return root / ".sp" / "autostart.json"


class RecordUnreadable(OSError):
    """The existing record cannot safely drive a switch."""


def _read(root: Path) -> dict[str, list[str]]:
    path = _record_path(root)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {k: [] for k in KINDS}
    except (OSError, ValueError) as exc:
        raise RecordUnreadable(f"cannot read the autostart record {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise RecordUnreadable(f"cannot read the autostart record {path}: expected an object")
    record = {}
    for kind in KINDS:
        paths = data.get(kind, [])
        if not isinstance(paths, list) or any(not isinstance(p, str) for p in paths):
            raise RecordUnreadable(f"cannot read the autostart record {path}: {kind} must be a list of paths")
        record[kind] = [p for p in paths if p.strip()]
    return record


def _write(root: Path, record: dict[str, list[str]]) -> None:
    path = _record_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as source:
            source.write(json.dumps(record, indent=2) + "\n")
            source.flush()
            os.fsync(source.fileno())
        replace_file(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _record_lock(root: Path):
    path = _record_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    return locked(path, timeout_s=None)


def _update_kind(root: Path, kind: str, mutator: Callable[[list[str]], list[str]]) -> list[str]:
    with _record_lock(root):
        record = _read(root)
        previous = list(record[kind])
        updated = mutator(previous)
        if updated != previous or not _record_path(root).exists():
            record[kind] = updated
            _write(root, record)
        return previous


def _atomic_write_file(path: Path, content: str | bytes, *, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = content.encode("utf-8") if isinstance(content, str) else content
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(raw)
            out.flush()
            os.fsync(out.fileno())
        if mode is not None:
            os.chmod(name, mode)
        replace_file(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _path_present(path: Path) -> bool:
    return path.exists() or (path.suffix == ".app" and path.with_name(f".{path.name}.sp-prev").is_dir())


def status(root: Path) -> dict[str, Any]:
    """Each kind: on when every file it wrote is still there."""
    try:
        record = _read(root)
    except RecordUnreadable:
        record = {k: [] for k in KINDS}
    out: dict[str, Any] = {}
    for kind in KINDS:
        paths = record[kind]
        out[kind] = {"on": bool(paths) and all(_path_present(Path(p)) for p in paths), "paths": paths}
    return out


# ---------------------------------------------------------------------------
# What each system reads
# ---------------------------------------------------------------------------


def _desktop_string(value: str) -> str:
    return value.replace("\\", "\\\\")


def _desktop_arg(arg: str) -> str:
    """Quote one Exec argument, then escape it as a desktop-entry string."""
    for ch in ("\\", '"', "`", "$"):
        arg = arg.replace(ch, "\\" + ch)
    arg = _desktop_string(arg).replace("%", "%%")
    return f'"{arg}"'


def desktop_exec(python: str, script: Path, command: str) -> str:
    # GIO looks up the first token before it expands field codes, even %%.
    prefix = "/usr/bin/env -- " if "%" in python else ""
    return f"{prefix}{_desktop_arg(python)} {_desktop_arg(str(script))} {command}"


def _desktop_entry(root: Path, python: str, command: str, comment: str, *, hidden: bool) -> str:
    lines = [
        "[Desktop Entry]",
        "Type=Application",
        f"Name={NAME}",
        f"Comment={comment}",
        f"Exec={desktop_exec(python, root / 'sp.py', command)}",
        f"Path={_desktop_string(str(root))}",
        f"Icon={_desktop_string(str(root / 'frontend' / 'public' / 'app-icon.png'))}",
        "Terminal=false",
        "Categories=Development;",
    ]
    if hidden:
        lines += ["NoDisplay=true", "X-GNOME-Autostart-enabled=true"]
    return "\n".join(lines) + "\n"


def _xdg_config(home: Path) -> Path:
    env = os.environ.get("XDG_CONFIG_HOME")
    return Path(env) if env and Path(env).is_absolute() else home / ".config"


def _linux_desktop_dir(home: Path) -> Path:
    """The desktop folder by the user's own name for it (it is translated:
    "Рабочий стол"), from user-dirs.dirs; ~/Desktop otherwise."""
    try:
        for line in (_xdg_config(home) / "user-dirs.dirs").read_text(encoding="utf-8").splitlines():
            if line.startswith("XDG_DESKTOP_DIR="):
                value = line.split("=", 1)[1].strip().strip('"').replace("$HOME", str(home))
                if value:
                    return Path(value)
    except OSError:
        pass
    return home / "Desktop"


def _trust(path: Path) -> None:
    """GNOME's desktop asks "Allow launching?" of a new desktop file until it
    is marked trusted; the operator turned it on, so it is. Without gio
    (another desktop) there is nothing to mark."""
    gio = shutil.which("gio")
    if gio:
        subprocess.run([gio, "set", str(path), "metadata::trusted", "true"],
                       capture_output=True, timeout=DESKTOP_TRUST_TIMEOUT_S, check=False)


def _launch_agent(root: Path, python: str) -> bytes:
    return plistlib.dumps({
        "Label": LABEL,
        "ProgramArguments": [python, str(root / "sp.py"), "up"],
        "WorkingDirectory": str(root),
        "RunAtLoad": True,
        # sp.py up starts the server and returns: what it started stays.
        "AbandonProcessGroup": True,
        "StandardOutPath": str(root / ".sp" / "autostart.log"),
        "StandardErrorPath": str(root / ".sp" / "autostart.log"),
        # launchd gives no shell PATH: without Homebrew's folders a server
        # started at login found neither tmux, node nor claude.
        "EnvironmentVariables": {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"},
    })


def _mac_app(app: Path, root: Path, python: str) -> None:
    app.parent.mkdir(parents=True, exist_ok=True)
    prev = app.with_name(f".{app.name}.sp-prev")
    if not app.exists() and prev.is_dir():
        replace_file(prev, app)
    for leftover in app.parent.glob(f".{app.name}.sp-stage-*"):
        if leftover.is_dir():
            shutil.rmtree(leftover, ignore_errors=True)
    stage = Path(tempfile.mkdtemp(prefix=f".{app.name}.sp-stage-", dir=app.parent))
    try:
        contents = stage / "Contents"
        (contents / "MacOS").mkdir(parents=True, exist_ok=True)
        _atomic_write_file(contents / "Info.plist", plistlib.dumps({
            "CFBundleName": NAME, "CFBundleDisplayName": NAME,
            "CFBundleIdentifier": "dev.slightly-parallel.open", "CFBundlePackageType": "APPL",
            "CFBundleExecutable": "open-slightly-parallel", "CFBundleShortVersionString": "1.0",
        }))
        launcher = contents / "MacOS" / "open-slightly-parallel"
        _atomic_write_file(
            launcher,
            f"#!/bin/sh\ncd {shlex.quote(str(root))} && exec "
            f"{shlex.quote(python)} {shlex.quote(str(root / 'sp.py'))} open\n",
            mode=0o755,
        )
        if prev.exists():
            shutil.rmtree(prev)
        if app.exists():
            replace_file(app, prev)
        replace_file(stage, app)
        if prev.exists():
            shutil.rmtree(prev, ignore_errors=True)
    except BaseException:
        if not app.exists() and prev.exists():
            try:
                replace_file(prev, app)
            except OSError:
                pass
        if stage.exists():
            shutil.rmtree(stage, ignore_errors=True)
        raise


def _windowless(python: str) -> str:
    """pythonw beside python, when there is one: no console window."""
    w = Path(python).with_name("pythonw.exe")
    return str(w) if w.exists() else python


def _windows_startup_cmd(root: Path, python: str) -> str:
    return (
        "@echo off\r\n"
        # The file is UTF-8 and cmd reads a batch file in the OEM code page:
        # a user folder with a non-ASCII letter started nothing, silently.
        "chcp 65001 >nul\r\n"
        f'cd /d "{root}"\r\n'
        f'start "" /b "{_windowless(python)}" "{root / "sp.py"}" up\r\n'
    )


def windows_shortcut_script(root: Path, python: str, folder: str) -> str:
    """PowerShell that makes the .lnk in a known folder
    ("Desktop", "Programs"): the folder is asked of Windows, which knows
    where a OneDrive-moved desktop is. It prints the path."""
    def q(s: str) -> str:
        return "'" + s.replace("'", "''") + "'"
    lines = [
        f"$p = Join-Path ([Environment]::GetFolderPath({q(folder)})) {q(NAME + '.lnk')}",
        "$s = (New-Object -ComObject WScript.Shell).CreateShortcut($p)",
        f"$s.TargetPath = {q(_windowless(python))}",
        f"$s.Arguments = {q(chr(34) + str(root / 'sp.py') + chr(34) + ' open')}",
        f"$s.WorkingDirectory = {q(str(root))}",
        f"$s.IconLocation = {q(str(root / 'frontend' / 'public' / 'favicon.ico'))}",
        f"$s.Description = {q('Opens ' + NAME + ', and starts it when it is not running')}",
        "$s.Save()",
        "Write-Output $p",
    ]
    return "; ".join(lines)


def _powershell(script: str) -> str:
    # UTF-8 out, both sides: a desktop path in another language ("Рабочий
    # стол") came back in the console's code page otherwise.
    script = "[Console]::OutputEncoding = [Text.Encoding]::UTF8; " + script
    done = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                          capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=WINDOWS_SHORTCUT_TIMEOUT_S, check=False)
    if done.returncode != 0:
        raise OSError(done.stderr.strip() or "PowerShell refused")
    return done.stdout.strip().splitlines()[-1]


# ---------------------------------------------------------------------------
# On and off
# ---------------------------------------------------------------------------


def _planned_paths(home: Path, system: str, kind: str) -> list[str]:
    if system == "linux":
        if kind == "autostart":
            return [str(_xdg_config(home) / "autostart" / f"{SLUG}.desktop")]
        menu = home / ".local" / "share" / "applications" / f"{SLUG}.desktop"
        desk = _linux_desktop_dir(home) / f"{SLUG}.desktop"
        return [str(menu), *([str(desk)] if desk.parent.is_dir() else [])]
    if system == "mac":
        if kind == "autostart":
            return [str(home / "Library" / "LaunchAgents" / f"{LABEL}.plist")]
        return [str(home / "Desktop" / f"{NAME}.app")]
    if kind == "autostart":
        appdata = Path(os.environ.get("APPDATA") or home / "AppData" / "Roaming")
        return [str(appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / f"{NAME}.cmd")]
    return [
        str(Path(_powershell(f"[Environment]::GetFolderPath('{folder}')")) / f"{NAME}.lnk")
        for folder in ("Desktop", "Programs")
    ]


def enable(root: Path, kind: str, *, home: Path | None = None, plat: str | None = None,
           python: str | None = None) -> list[str]:
    """Write what ``kind`` needs; returns the files written. Writing it again
    writes the same files: a moved folder or a new Python is picked up."""
    if kind not in KINDS:
        raise ValueError(f"unknown: {kind}")
    home = home or Path.home()
    python = python or launcher_python(root)
    system = platform_key(plat)
    planned = _planned_paths(home, system, kind)
    # Persist the intended launcher paths under the record lock before writing OS
    # files so concurrent enables preserve both kinds and a kill never leaves an
    # untracked launcher that disable() cannot clear.
    previous = _update_kind(root, kind, lambda old: list(dict.fromkeys([*old, *planned])))
    written: list[str] = []
    try:
        if system == "linux":
            if kind == "autostart":
                path = Path(planned[0])
                _atomic_write_file(
                    path,
                    _desktop_entry(root, python, "up", "Starts the Slightly Parallel server at login", hidden=True),
                )
                written.append(str(path))
            else:
                entry = _desktop_entry(root, python, "open",
                                       "Opens Slightly Parallel, and starts it when it is not running",
                                       hidden=False)
                menu = home / ".local" / "share" / "applications" / f"{SLUG}.desktop"
                for raw in planned:
                    path = Path(raw)
                    _atomic_write_file(path, entry, mode=0o755)
                    if path.parent != menu.parent:
                        _trust(path)
                    written.append(str(path))
        elif system == "mac":
            if kind == "autostart":
                path = Path(planned[0])
                _atomic_write_file(path, _launch_agent(root, python))
                written.append(str(path))
            else:
                app = Path(planned[0])
                _mac_app(app, root, python)
                written.append(str(app))
        else:
            if kind == "autostart":
                path = Path(planned[0])
                _atomic_write_file(path, _windows_startup_cmd(root, python))
                written.append(str(path))
            else:
                for folder in ("Desktop", "Programs"):
                    written.append(_powershell(windows_shortcut_script(root, python, folder)))
    except BaseException:
        kept = [p for p in planned if _path_present(Path(p))]
        _update_kind(root, kind, lambda _cur: list(dict.fromkeys([*previous, *kept])))
        raise
    _update_kind(root, kind, lambda _cur: written)
    return written


def disable(root: Path, kind: str, *, plat: str | None = None) -> list[str]:
    """Remove what ``kind`` wrote, and only that; returns what was removed."""
    if kind not in KINDS:
        raise ValueError(f"unknown: {kind}")
    with _record_lock(root):
        record = _read(root)
        targets = list(record[kind])
    removed: list[str] = []
    remaining: list[str] = []
    for raw in targets:
        path = Path(raw)
        prev = path.with_name(f".{path.name}.sp-prev") if path.suffix == ".app" else None
        try:
            if path.parent.is_dir():
                for leftover in path.parent.glob(f".{path.name}.sp-stage-*"):
                    if leftover.is_dir():
                        shutil.rmtree(leftover)
                for leftover_tmp in path.parent.glob(f".{path.name}.*.tmp"):
                    if leftover_tmp.is_file():
                        leftover_tmp.unlink(missing_ok=True)
            did_remove = False
            if path.is_dir() and path.suffix == ".app":
                shutil.rmtree(path)
                did_remove = True
            elif path.exists():
                path.unlink()
                did_remove = True
            if prev is not None and prev.is_dir():
                shutil.rmtree(prev)
                did_remove = True
            if not did_remove:
                continue
            removed.append(raw)
        except OSError:
            if _path_present(path):
                remaining.append(raw)
            continue
    _update_kind(root, kind, lambda _cur: remaining)
    return removed
