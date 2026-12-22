"""Advisory only, after a manual terminal action has succeeded."""
import logging

from . import access, contract as c, mode
from .store import Store

log = logging.getLogger("sp.terminal")


def warn_transfers(view, results):
    """One snapshot per action, including Restore all. Never interfere with launch."""
    try:
        root = view.data_root
        agents = {aid for aid, _ in results if aid}
        if not agents or not mode.team_enabled(root) or not Store.exists(root):
            return
        with Store.open(root, "operator", view) as store:
            enabled = mode.registry_projects(store)
            if not enabled:
                return
            seats = sorted((s for s in store.all(c.Participation) if s.agent_id in agents and s.workspace_id),
                           key=lambda s: s.joined_at)
            latest = {(s.agent_id, s.session_ref): s.workspace_id for s in seats}
            places = {place.id: place for place in store.all(c.Workspace) if place.project in enabled}
        warnings = {}
        for (agent, ref), key in latest.items():
            if not ref or not (place := places.get(key)):
                continue
            writer = place.writer_id
            if not writer or writer == agent:
                continue
            meta = access.member(view, agent, place.project)
            if meta and meta.get("session_ref") == ref and access.member(view, writer, place.project):
                warnings[agent] = writer
        for aid, result in results:
            if aid in warnings:
                result["workspace_transferred_to"] = warnings[aid]
    except Exception:  # A damaged registry must not turn a manual launch into an error.
        log.warning("Could not check workspace ownership after terminal launch")
