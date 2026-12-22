"""Prepare one registered directory without invoking Git."""
import os
from pathlib import Path

from ..file_safety import file_number
from . import contract as c, registry, workspace


class DirectoryChanged(workspace.UncertainWorkspace):
    def __init__(self):
        super().__init__("Cannot confirm the original directory after a move or restore. Check the workspace before retrying.")


def _current(path):
    try:
        return workspace.checked(path).stat()
    except (OSError, workspace.InvalidWorkspace) as error:
        raise DirectoryChanged() from error


def same_directory(saved, current):
    return bool(current[1]) and saved == list(current)


def verify(path, reserved):
    if not os.path.samestat(_current(path), reserved):
        raise DirectoryChanged()


def destination(root: Path, request, *, owned=False) -> Path:
    if request.branch or request.base:
        raise workspace.InvalidWorkspace("A directory needs no branch or base")
    # A retry must verify the existing directory by identity, not reserve it again.
    if owned:
        return root / request.path
    return workspace.destination(root, request.path)


def check_free(store, path: Path):
    registry.check_free(store, "directory", str(path))


def prepare(runner, root: Path, place):
    request = runner.spec.workspace
    owned = bool(place and place.owned)
    path = destination(root, request, owned=owned)
    if place and owned:
        if path != Path(place.directory):
            raise DirectoryChanged()
        reserved = _current(path)
        if not same_directory(runner.identity, file_number(reserved)):
            raise DirectoryChanged()
        return place, reserved

    with runner.transaction() as store:
        runner.verify_access(store)
        check_free(store, path)
        if not place:
            place = store.add(c.Workspace, "planned", project=runner.command.project,
                              workspace_type=request.type, directory=str(path), temporary=request.temporary)
            runner.item = store.edit(runner.item, "workspace", workspace_id=place.id)
        elif place.directory != str(path):
            place = store.edit(place, "retry path", directory=str(path))
    runner.begin("directory")
    reserved = workspace.reserve(path)
    verify(path, reserved)
    identity = list(file_number(reserved))
    place = runner.created(place, "directory", str(path), directory_identity=identity)
    return place, reserved
