"""Restore only current team participants when the operator explicitly asks."""
import logging

from fastapi import HTTPException

from .. import termlib
from . import access, mode, workspace_recovery
from .store import Store


def requested(body, root):
    active = body.get("active_only", False)
    if type(active) is not bool:
        raise HTTPException(422, "active_only must be a boolean")
    if active and not mode.team_enabled(root):
        raise HTTPException(409, "Team mode is off")
    return active


def session_refs(view):
    return {str(agent["agent_id"]): str(agent["session_ref"]) for agent in view.agents()
            if agent.get("agent_id") and agent.get("session_ref")}


def facts(store, row, refs, project=None, index=None):
    agent, project = row.get("agent_id"), project or row.get("project")
    session = refs.get(agent)
    if not agent or not session or not project or termlib.role_of(row) == "server":
        return access.MembershipFacts().model_dump(mode="json")
    return access.membership_facts(store, agent, session, project, index=index).model_dump(mode="json")


def annotate(view, items, refs=None, *, project=None, places=False):
    if not items or not mode.team_enabled(view.data_root):
        return
    from .snapshot import seated
    try:
        if refs is None:
            refs = session_refs(view)
        view = access.OneReading(view)
        if members := seated(view.data_root):
            view.ahead(members)      # Files before the lock: every command waits for it.
        with Store.open(view.data_root, "operator", view, timeout_s=0) as store:
            index = access.seat_index(store)
            view.settle(frozenset(p.agent_id for seats in index.values() for p in seats if not p.left_at))
            memberships = [facts(store, row, refs, project, index) for row in items]
            bindings = [workspace_recovery.managed(store, row) for row in items] if places else []
    except (HTTPException, OSError, ValueError):
        # The operator can still use the original unfiltered recovery path.
        logging.getLogger("sp.terminal").warning("Could not check team membership for terminal recovery")
        return
    if places:
        workspace_recovery.annotate(view.data_root, items, bindings)
    for row, membership in zip(items, memberships):
        row.update(membership)


def skipped(view, row, refs):
    # A previous terminal may have taken seconds to resume. Recheck before each start.
    reason = "membership_unavailable"
    try:
        if mode.team_enabled(view.data_root):
            with Store.open(view.data_root, "operator", view) as store:
                current = facts(store, row, refs)
            if current["active_member"]:
                return None
            reason = "replaced" if current["replacement"] else "not_member"
    except (HTTPException, OSError, ValueError):
        logging.getLogger("sp.terminal").warning("Could not confirm active participation before restore")
    return {"id": row["id"], "label": row.get("label") or "", "ok": False, "status": "skipped",
            "reason": reason, "error": "", "command": ""}
