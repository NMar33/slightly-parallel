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


def prepare(runner, root: Path, place):
    request = runner.spec.workspace
    if request.branch or request.base:
        raise workspace.InvalidWorkspace("A directory needs no branch or base")
    if place and place.owned:
        path = Path(place.directory)
        if path != root / request.path:
            raise DirectoryChanged()
        reserved = _current(path)
        if not same_directory(runner.identity, file_number(reserved)):
            raise DirectoryChanged()
        return place, reserved

    path = workspace.destination(root, request.path)
    with runner.transaction() as store:
        runner.verify_access(store)
        registry.check_free(store, "directory", str(path))
        if not place:
            place = store.add(c.Workspace, "planned", project=runner.command.project,
                              workspace_type=request.type, directory=str(path))
            runner.item = store.edit(runner.item, "workspace", workspace_id=place.id)
        elif place.directory != str(path):
            place = store.edit(place, "retry path", directory=str(path))
    runner.begin("directory")
    reserved = workspace.reserve(path)
    verify(path, reserved)
    identity = list(file_number(reserved))
    place = runner.created(place, "directory", str(path), directory_identity=identity)
    return place, reserved
