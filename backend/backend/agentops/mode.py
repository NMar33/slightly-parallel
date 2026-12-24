"""Two independent switches. Hook callers import only the team check."""
import logging
from typing import NamedTuple


from .. import app_settings
from . import unchanged

SETTING = "agents.multi_agent_development"


class Flags(NamedTuple):
    team: bool
    registry: bool


def team_enabled(root, store=None):
    def read():
        return app_settings.load(root)[SETTING]

    return read() if store is None else store.team_mode(read)


def shown(root):
    """The mode for an answer that only shows. A command asks ``team_enabled``."""
    try:
        return unchanged.read(root / app_settings.SETTINGS_FILENAME, "team mode", lambda: team_enabled(root))
    except OSError:
        return team_enabled(root)


def pause_before_enabling(root, view, updates):
    """Teams saved while the mode was off come back paused, so nothing starts before
    a person looks. Runs before the setting is written: a failure in between leaves
    paused teams under a mode that is still off."""
    from . import contract as c
    from .store import Store

    if not updates.get(SETTING) or team_enabled(root) or not Store.exists(root):
        return
    with Store.open(root, "operator", view, write=True) as store:
        for team in store.all(c.Team):
            if team.status == "active":
                store.edit(team, "mode enabled", status="paused")


def flags(root, project, *, store=None):
    from . import contract as c
    from .store import Store

    if store is None:
        if not Store.exists(root):
            return Flags(team_enabled(root), False)
        with Store.open(root, "operator") as current:
            return flags(root, project, store=current)
    return Flags(team_enabled(root, store),
                 any(s.project == project and s.registry for s in store.all(c.ProjectSettings)))


def recover(root, view=None, *, startup=True):
    """Repair working state at server startup, without starting any actor."""
    from fastapi import HTTPException
    from .store import Store

    if not Store.exists(root) or not (team_enabled(root) or any_registry(root)):
        return
    try:
        with Store.open(root, "operator", view, write=True) as store:
            if startup:
                store._state.project(root / "agentops")
            if team_enabled(root) and view is not None:
                from .spawn import expire_launches
                expire_launches(store)
    except HTTPException as exc:
        logging.getLogger(__name__).warning("AgentOps unavailable: %s", exc.detail)


def registry_projects(store) -> set[str]:
    from . import contract as c

    return {cfg.project for cfg in store.all(c.ProjectSettings) if cfg.registry}


def any_registry(root, projects=None):
    from .store import Store

    from fastapi import HTTPException

    if not Store.exists(root):
        return False
    try:
        with Store.open(root, "operator") as store:
            enabled = registry_projects(store)
            return bool(enabled) if projects is None else not enabled.isdisjoint(projects)
    except HTTPException:
        # Discovery must not disable unrelated tools if the journal needs repair.
        return False
