"""Where a chat's folder lives: the one resolver (tk_d1d25a4d).

Every chat is a folder ``<data root>/projects/<project>/chats/<agent>/``
(chat.md, meta.json, turns.jsonl, work.jsonl, usage.jsonl …). The server,
the capture hooks and the scripts all build that path here, so the layout is
named once (tests/test_chat_paths_guard.py fails on a path built by hand).

Standard library only and no relative imports: the hooks load this file by
path (scripts/hooks/capture.py, ``_backend_module``).

The listings mirror what the code they replace did with ``Path.glob``:
hidden entries count, a symlink to a folder counts as a folder, a folder
that cannot be listed yields nothing. ``sort=False`` keeps the order the
file system lists in, which is the order glob gave.

``has=`` keeps a folder when the named entry exists, even as a broken
symlink (``os.path.lexists``), on every Python version. The globs it
replaced differed by version there: Python 3.12 and later match a literal
last part by name from the listing (a broken symlink matches), 3.11 checks
it with ``Path.exists`` (it does not). The replaced code ran on 3.12 in the
no-change proof; a chat whose meta.json is a broken symlink is listed, and
its reader then fails to read it as before.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path, PurePath
from typing import Any, Iterator

PROJECTS = "projects"
# A project code is a folder name under ``projects/``: letters, digits and
# a few punctuation marks, never a path. The same shape ``artifactlib``
# has always enforced — the other three guards checked only ``is_dir()``,
# and ``..`` passes that (``<data_root>/projects/..`` is a directory), so a
# write addressed to project ".." landed outside the projects tree.
PROJECT_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def is_code(code: str) -> bool:
    """``code`` has the shape of a project code: one folder name, no path."""
    return bool(PROJECT_CODE_RE.match(code)) and ".." not in code


CHATS = "chats"
CHATS_API = "/api/chats"
CHATS_API_PREFIX = "/api/chats/"
MEMORY = "memory"
MEMORY_REPLAY = "memory_replay"
PENDING_CAPTURE = "pending-capture"
#: A chat folder on its way into a project (the one-chat move, chatmove.py):
#: ``<chats>/.incoming-<agent>``. No listing counts it as a chat.
INCOMING = ".incoming-"


def project_dir(root: str | os.PathLike[str], project: str) -> Path:
    """``<root>/projects/<project>``."""
    return Path(root) / PROJECTS / project


def chats_in(project_folder: str | os.PathLike[str]) -> Path:
    """The chats folder of a project's folder: ``<project folder>/chats``."""
    return Path(project_folder) / CHATS


def chats_root(root: str | os.PathLike[str], project: str) -> Path:
    """``<root>/projects/<project>/chats``: the folder of the project's chats."""
    return chats_in(project_dir(root, project))


def chats_root_of(folder: str | os.PathLike[str]) -> Path:
    """The chats folder a chat's folder sits in (its siblings' parent)."""
    return Path(folder).parent


def project_folder_of(folder: str | os.PathLike[str]) -> str:
    """The name of the project folder a chat's folder sits in (not meta's
    ``project``, see project_of)."""
    return Path(folder).parent.parent.name


def folder(root: str | os.PathLike[str], project: str, agent: str) -> Path:
    """``<root>/projects/<project>/chats/<agent>``: the chat's folder."""
    return Path(root) / PROJECTS / project / CHATS / agent


def incoming(root: str | os.PathLike[str], project: str, agent: str) -> Path:
    """``<root>/projects/<project>/chats/.incoming-<agent>``: where the
    one-chat move copies a chat before it renames the copy into place."""
    return chats_root(root, project) / (INCOMING + agent)


def is_chat_file(rel: str | os.PathLike[str]) -> bool:
    """A path relative to the data root that lies in a project's chats
    folder: ``projects/<project>/chats/…``."""
    parts = PurePath(rel).parts
    return len(parts) >= 3 and parts[0] == PROJECTS and parts[2] == CHATS


def is_chat_memory_parts(parts: tuple[str, ...]) -> bool:
    """``parts`` relative to the data root lie inside a chat's memory folder:
    ``projects/<project>/chats/<agent>/memory/…``."""
    return len(parts) >= 5 and parts[0] == PROJECTS and parts[2] == CHATS and parts[4] == MEMORY


def is_chat_spool_parts(parts: tuple[str, ...]) -> bool:
    """``parts`` relative to the data root lie inside a chat's pending capture spool:
    ``projects/<project>/chats/<agent>/pending-capture/…``."""
    return len(parts) >= 5 and parts[0] == PROJECTS and parts[2] == CHATS and parts[4] == PENDING_CAPTURE


def is_chat_memory_file(rel: str | os.PathLike[str]) -> bool:
    """A path relative to the data root inside a chat's memory folder:
    ``projects/<project>/chats/<agent>/memory/…``."""
    return is_chat_memory_parts(PurePath(rel).parts)


def is_project_memory_parts(parts: tuple[str, ...]) -> bool:
    """``parts`` relative to the data root lie inside a project's operational memory folder:
    ``projects/<project>/memory/…`` (never matches a project named ``memory``)."""
    return len(parts) >= 3 and parts[0] == PROJECTS and parts[2] == MEMORY


def is_project_memory_file(rel: str | os.PathLike[str]) -> bool:
    """A path relative to the data root inside a project's operational memory folder:
    ``projects/<project>/memory/…``."""
    return is_project_memory_parts(PurePath(rel).parts)


def is_project_memory_replay_parts(parts: tuple[str, ...]) -> bool:
    """``parts`` relative to the data root lie inside a project's textless replay snapshot cache:
    ``projects/<project>/memory/memory_replay/…`` (including ``memory_replay`` itself)."""
    return len(parts) >= 4 and parts[0] == PROJECTS and parts[2] == MEMORY and parts[3] == MEMORY_REPLAY


def folders_in(chats: str | os.PathLike[str], *, skip_symlinks: bool = False) -> list[Path]:
    """The chat folders in a chats folder, sorted; [] when it is not a
    folder. Raises OSError when it cannot be listed (as ``iterdir`` does)."""
    chats = Path(chats)
    if not chats.is_dir():
        return []
    return sorted(p for p in chats.iterdir() if p.is_dir() and not (skip_symlinks and p.is_symlink())
                  and not p.name.startswith(INCOMING))


def _listed(path: Path, sort: bool) -> list[Path]:
    """The folders in ``path`` (a symlink to a folder counts); [] when it
    cannot be listed — glob's way."""
    try:
        with os.scandir(path) as it:
            entries = list(it)
    except OSError:
        return []
    out: list[Path] = []
    for e in entries:
        try:
            if e.is_dir():
                out.append(path / e.name)
        except OSError:
            continue
    return sorted(out) if sort else out


def iter_chats(root: str | os.PathLike[str], project: str | None = None, *, has: str | None = None,
               sort: bool = True) -> Iterator[tuple[str, str, Path]]:
    """``(project, agent, folder)`` for every chat folder under ``root``, or
    under one project. ``has`` keeps only the folders where that entry
    exists; ``sort`` orders by project, then agent (else the listing's own
    order)."""
    if project is None:
        projects = _listed(Path(root) / PROJECTS, sort)
    else:
        projects = [project_dir(root, project)]
    for proj in projects:
        for f in _listed(chats_in(proj), sort):
            if f.name.startswith(INCOMING):
                continue  # a move under way (chatmove.py), not a chat yet
            if has is None or os.path.lexists(f / has):
                yield proj.name, f.name, f


def folder_names(path: str) -> list[str]:
    """The names of the folders in ``path``, in the listing's order; [] when it cannot be listed."""
    try:
        with os.scandir(path) as it:
            entries = list(it)
    except OSError:
        return []
    names = []
    for e in entries:
        try:
            if e.is_dir():
                names.append(e.name)
        except OSError:
            continue
    return names


def names_a_folder(agent: str) -> bool:
    """Whether an agent id can be a chat folder's name, and never a path out of the chats."""
    return bool(agent) and agent not in {".", ".."} and not any(mark in agent for mark in "/\\:")


def is_project_name(name: str) -> bool:
    """Whether a folder in ``projects/`` is a project's: not a hidden one."""
    return not name.startswith(".")


def is_there(path: Path) -> bool | None:
    """Whether a file is there; None when nobody can look now (no right, a failing disk)."""
    try:
        path.stat()
    except (FileNotFoundError, NotADirectoryError, ValueError):   # ValueError: no path can have this name
        return False
    except OSError:
        return None
    return True


def maybe_there(path: Path) -> bool:
    """Whether a file is there. One that cannot be looked at now is."""
    return is_there(path) is not False


def may_have_chat(root: str | os.PathLike[str], agent: str, *, unseen: bool = False) -> bool:
    """Whether a chat of this agent (its meta.json) is on disk, or may be: a folder that cannot be opened now can hold it.
    A chat that was not found is gone only when this says no. With ``unseen`` a chat that can be looked at
    does not count, only one that cannot. ``folders_of`` gives the folders that are there for sure."""
    if not names_a_folder(agent):
        return False
    try:
        projects = [name for name in os.listdir(Path(root) / PROJECTS) if is_project_name(name)]
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    chats = (folder(root, project, agent) for project in projects)
    return any(look is None or look and not unseen for look in (is_there(chat / "meta.json") for chat in chats))


def folders_of(root: str | os.PathLike[str], agent: str, *, has: str | None = None) -> Iterator[tuple[str, Path]]:
    """``(project, folder)`` for every project that has a chat folder named
    ``agent``, by project; with ``has``, only where that entry exists."""
    for proj in _listed(Path(root) / PROJECTS, True):
        f = folder(root, proj.name, agent)
        if os.path.lexists(f / has) if has is not None else f.is_dir():
            yield proj.name, f


def project_of(folder: str | os.PathLike[str], meta: dict[str, Any] | None = None) -> str:
    """The chat's project: meta.json's ``project`` when it names one, else
    the project folder the chat sits in. ``meta`` is the chat's meta.json
    when the caller has read it already."""
    folder = Path(folder)
    if meta is None:
        try:
            got = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            got = None
        meta = got if isinstance(got, dict) else {}
    named = meta.get("project")
    return named.strip() if isinstance(named, str) and named.strip() else folder.parent.parent.name


def checked_name(value: Any) -> str:
    name = str(value or "").strip()
    if not name or len(name) > 80:
        raise ValueError("name must be 1-80 characters")
    return name


def set_name(meta_path: Path, name: str, *, keep: bool = False) -> bool:
    """Write a chat's display name. ``keep`` leaves a name that somebody already gave."""
    from .file_safety import acquire_flock, atomic_write_json
    from .hookshared import agent_name, lock_path

    # The capture hook takes this lock for its own writes, so a rename landing
    # mid-turn cannot revert pending_turn and drop a reply.
    with acquire_flock(lock_path(meta_path)):
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except OSError as exc:
            raise ValueError(str(exc)) from exc
        if keep and agent_name(meta, use_title=False):
            return False
        atomic_write_json(meta_path, meta | {"agent_name": name})
    return True
