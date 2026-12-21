"""Two independent switches. Hook callers import only the team check."""
import logging
from typing import NamedTuple


from .. import app_settings


class Flags(NamedTuple):
    team: bool
    registry: bool


def team_enabled(root):
    return app_settings.load(root)["agents.multi_agent_development"]


def flags(root, project, *, store=None):
    from . import contract as c
    from .store import Store

    if store is None:
        if not Store.exists(root):
            return Flags(team_enabled(root), False)
        with Store.open(root, "operator") as current:
            return flags(root, project, store=current)
    return Flags(team_enabled(root), any(s.project == project and s.registry for s in store.all(c.ProjectSettings)))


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


def any_registry(root, projects=None):
    from . import contract as c
    from .store import Store

    from fastapi import HTTPException

    if not Store.exists(root):
        return False
    try:
        with Store.open(root, "operator") as store:
            return any(cfg.registry and (projects is None or cfg.project in projects)
                       for cfg in store.all(c.ProjectSettings))
    except HTTPException:
        # Discovery must not disable unrelated tools if the journal needs repair.
        return False
