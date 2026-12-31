"""Recognise synchronised working folders and report untrusted sibling copies."""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import threading
from pathlib import Path
from xml.etree import ElementTree

from .file_safety import DATA_BACKUP_FOLDER, GIT_BACKUP_FOLDER, own_store

log = logging.getLogger(__name__)
CONFIG_MAX_BYTES = 1024 * 1024
MANAGED_SUFFIXES = (".csv", ".json", ".jsonl", ".sqlite", ".sqlite-wal", ".sqlite-shm", ".db", ".md", ".parquet")
EXCLUDED = frozenset({".git", ".trash", ".stversions", ".dropbox.cache", "node_modules"})
STRONG_COPY = re.compile(r" \([^()]*conflicted copy[^()]*\)|\.sync-conflict-[^.]+", re.IGNORECASE)
NUMBERED_COPY = re.compile(r" \([1-9][0-9]*\)(?=\.|$)")


def _config(path: Path) -> bytes:
    try:
        with path.open("rb") as source:
            data = source.read(CONFIG_MAX_BYTES + 1)
            return data if len(data) <= CONFIG_MAX_BYTES else b""
    except OSError:
        return b""


def _dropbox_roots(home: Path):
    config_dirs = [home / ".dropbox", *(Path(value) / "Dropbox" for var in ("APPDATA", "LOCALAPPDATA")
                                         if (value := os.environ.get(var)))]
    for folder in config_dirs:
        try:
            accounts = json.loads(_config(folder / "info.json"))
        except (ValueError, UnicodeError):
            continue
        if isinstance(accounts, dict):
            for account in accounts.values():
                if isinstance(account, dict) and isinstance(account.get("path"), str):
                    yield Path(account["path"]), "Dropbox"


def _syncthing_roots(home: Path):
    for folder in (home / ".local/state/syncthing", home / ".config/syncthing",
                   Path(os.environ.get("XDG_STATE_HOME") or home / ".local/state") / "syncthing",
                   Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config") / "syncthing"):
        try:
            cfg = ElementTree.fromstring(_config(folder / "config.xml"))
        except (ElementTree.ParseError, LookupError, ValueError):
            continue
        for shared in cfg.findall("folder"):
            if path := shared.get("path"):
                yield (home / path[2:] if path.startswith("~/") else Path(path)), "Syncthing"


def _windows_roots():
    for var in ("OneDrive", "OneDriveCommercial", "OneDriveConsumer"):
        if value := os.environ.get(var):
            yield Path(value), "OneDrive"
    if sys.platform != "win32":
        return
    import winreg

    registry = r"Software\Microsoft\Windows\CurrentVersion\Explorer\SyncRootManager"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, registry) as entries:
                for index in range(winreg.QueryInfoKey(entries)[0]):
                    name = winreg.EnumKey(entries, index)
                    try:
                        with winreg.OpenKey(entries, name + r"\UserSyncRoots") as roots:
                            for value_index in range(winreg.QueryInfoKey(roots)[1]):
                                _, value, _ = winreg.EnumValue(roots, value_index)
                                if isinstance(value, str):
                                    brands = (("onedrive", "OneDrive"), ("icloud", "iCloud Drive"),
                                              ("googledrive", "Google Drive"), ("dropbox", "Dropbox"))
                                    provider = next((brand for prefix, brand in brands if name.casefold().startswith(prefix)),
                                                    "Windows sync client")
                                    yield Path(os.path.expandvars(value)), provider
                    except OSError:
                        continue
        except OSError:
            continue


def _mount_roots():
    if not sys.platform.startswith("linux"):
        return
    clients = {"drivefs": "Google Drive", "google-drive-ocamlfuse": "Google Drive", "onedrive": "OneDrive"}
    for line in _config(Path("/proc/self/mountinfo")).decode(errors="replace").splitlines():
        mount, separator, fs = line.partition(" - ")
        fields, kind = mount.split(), fs.split()
        if separator and len(fields) > 4 and kind:
            provider = clients.get(kind[0].removeprefix("fuse.").casefold())
            if provider:
                path = re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), fields[4])
                yield Path(path), provider


def synced_folder(path: Path) -> dict[str, str] | None:
    """Use resolved paths and concrete client evidence, even for an unborn child."""
    try:
        actual = path.resolve()
    except (OSError, RuntimeError):
        return None
    for ancestor in (actual, *actual.parents):
        for marker, provider in ((".dropbox", "Dropbox"), (".stfolder", "Syncthing")):
            try:
                if (ancestor / marker).exists():
                    return {"provider": provider, "root": str(ancestor)}
            except OSError:
                continue
    try:
        home = Path.home()
        drivers = (home / "Library/CloudStorage").resolve()
    except (OSError, RuntimeError):
        return None
    apple = home / "Library/Mobile Documents/com~apple~CloudDocs"
    cloud = []
    if actual.is_relative_to(drivers) and actual != drivers:
        domain = actual.relative_to(drivers).parts[0]
        brands = (("dropbox", "Dropbox"), ("onedrive", "OneDrive"), ("googledrive", "Google Drive"))
        provider = next((brand for prefix, brand in brands if domain.casefold().startswith(prefix)), "CloudStorage")
        cloud.append((drivers / domain, provider))
    roots = (*cloud, (apple, "iCloud Drive"), *_dropbox_roots(home), *_syncthing_roots(home),
             *_windows_roots(), *_mount_roots())
    matches = []
    for candidate, provider in roots:
        if candidate.is_absolute():
            try:
                registered = candidate.resolve()
                if actual.is_relative_to(registered):
                    matches.append((len(registered.parts), provider, str(registered)))
            except (OSError, RuntimeError):
                continue
    if not matches:
        return None
    _, provider, root = max(matches)
    return {"provider": provider, "root": root}


def _original(name: str) -> tuple[str, bool] | None:
    plain = STRONG_COPY.sub("", name)
    strong = plain != name
    if not strong:
        plain = NUMBERED_COPY.sub("", name)
    if plain != name and plain.casefold().endswith(MANAGED_SUFFIXES):
        return plain, strong
    return None


def conflict_copy(path: Path) -> bool:
    found = _original(path.name)
    try:
        return found is not None and (found[1] or path.with_name(found[0]).is_file())
    except OSError:
        return False


class StorageSync:
    """One active data root. Scans the names, never the contents of copies."""

    def __init__(self, root: Path):
        try:
            self.root = root.resolve()
        except (OSError, RuntimeError):
            self.root = root.absolute()
        self.sync = synced_folder(self.root)
        self._lock = threading.Lock()
        self._conflicts: set[str] = set()
        self.refresh()
        if self.sync:
            log.warning("Working data folder is synchronized by %s. See Setup before moving working data.",
                        self.sync["provider"])

    def refresh(self) -> None:
        with self._lock:
            copies = set()
            for folder, directories, files in os.walk(self.root):
                base = Path(folder)
                top = base == self.root
                # The copies of the projects' git repositories (gitmirror.py) are git's own files, none of
                # them a record: the real folder of that name at the top of the data folder, and only that.
                # Because _physical skips symlinks and Windows junctions at every level, own_store can only
                # match direct children of self.root (avoiding per-subdirectory Path.resolve() calls).
                directories[:] = [
                    name for name in directories
                    if name not in EXCLUDED and self._physical(base / name)
                    and (
                        not top
                        or (
                            not own_store(self.root, base / name, GIT_BACKUP_FOLDER)
                            and not own_store(self.root, base / name, DATA_BACKUP_FOLDER)
                        )
                    )
                ]
                for name in files:
                    path = base / name
                    if conflict_copy(path):
                        copies.add(str(path))
            if added := copies - self._conflicts:
                log.warning("Found %d conflict copies. See Setup for their paths.", len(added))
            self._conflicts = copies

    @staticmethod
    def _physical(path: Path) -> bool:
        try:
            return not path.is_symlink() and (os.name != "nt" or path.resolve() == path)
        except (OSError, RuntimeError):
            return False

    def note_event(self, path: str | None) -> None:
        if path is None or _original(Path(path).name) is None:
            return
        candidate = Path(path)
        try:
            candidate = candidate.parent.resolve() / candidate.name
            relative = candidate.relative_to(self.root)
            if (
                EXCLUDED.intersection(relative.parts)
                or own_store(self.root, candidate, GIT_BACKUP_FOLDER)
                or own_store(self.root, candidate, DATA_BACKUP_FOLDER)
            ):
                return
            with self._lock:
                if candidate.is_file() and conflict_copy(candidate):
                    self._conflicts.add(str(candidate))
                else:
                    self._conflicts.discard(str(candidate))
        except (OSError, RuntimeError, ValueError):
            return

    def report(self) -> dict:
        with self._lock:
            return {"sync": self.sync, "conflicts": sorted(self._conflicts)}
