"""Two independent switches. Hook callers import only the team check."""
import logging
from typing import NamedTuple

from .. import app_settings, file_safety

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
        return file_safety.read_changed(root / app_settings.SETTINGS_FILENAME, "team mode", lambda: team_enabled(root))
    except OSError:
        return team_enabled(root)


def before_enabling(root, view, updates):
    """What waits for each active team when the operator is about to turn the mode on, or None when they are not.
    Counted before the setting is written: from then on the timer sends it."""
    from collections import Counter

    from . import contract as c, delivery
    from .store import Store

    if not updates.get(SETTING) or team_enabled(root) or not Store.exists(root):
        return None
    with Store.open(root, "operator", view) as store:
        counts = Counter(team for _, team in delivery.waiting(store, None))
        return {team.id: counts[team.id] for team in store.all(c.Team) if team.status == "active"}


def record_enabled(root, view, waited):
    """A team keeps the state it had. So the journal says what the switch let go, zero too."""
    from . import contract as c
    from .journal import ENABLED
    from .store import Store

    if waited is None:
        return
    at = c.timestamp()
    with Store.open(root, "operator", view, write=True) as store:
        for team, count in waited.items():
            store.add(c.Observation, ENABLED, source="cli", at=at, external_id=team, fact=f"{ENABLED}:{count}")


def save_settings(root, view, updates, *, trace=None):
    """Save app settings while recording the AgentOps enablement observation when turned on."""
    run = (lambda fn, *args: trace(fn, *args)) if trace is not None else (lambda fn, *args: fn(*args))
    waited = run(before_enabling, root, view, updates)
    values = app_settings.save(root, updates)
    run(record_enabled, root, view, waited)
    return values


def enable(root, view):
    """Enable multi-agent development and record any released waiting count."""
    return save_settings(root, view, {SETTING: True})


def last_enabled(store, teams):
    """The last time the mode was turned on, for the teams on the page: what waited then and what waits now."""
    from collections import Counter

    from . import contract as c, delivery

    shown = {team: store.get(c.Observation, key) for team, key in store._state.enabled.items() if team in teams}
    if not shown:
        return None
    now = Counter(team for _, team in delivery.waiting(store, None))
    return {"at": next(iter(shown.values())).at.isoformat(), "teams": [
        {"team_id": team, "waited": int(row.fact.rpartition(":")[2]), "waiting": now[team]} for team, row in shown.items()]}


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
                store._state.project(root / "agentops", every=True)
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
