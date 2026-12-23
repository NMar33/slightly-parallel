"""Recheck a Registry reminder against the committed journal, also in standalone capture."""
from types import SimpleNamespace

from .. import agent_roles, memberships, tablink
from .journal import decode
from .mode import team_enabled


def current(state, group):
    project, owner, _, _, revisions = group
    for revision in revisions:
        key = revision.partition(":")[0]
        saved = state.latest.get("Resource", {}).get(key)
        if saved:
            item = decode(saved)
            if (item["project"] == project and item["status"] == "review"
                    and (not owner or item["owner"] == owner) and item["notification_key"] == revision
                    and state.owners[key][-1][2] <= int(revision.partition(":")[2])):
                return True
    return False


def allowed(root, state, group, to):
    project, owner, target, _, _ = group
    if to != target or not current(state, group):
        return False
    rows = state.latest
    if not any(cfg["project"] == project and cfg["registry"]
               for cfg in map(decode, rows.get("ProjectSettings", {}).values())):
        return False
    view = SimpleNamespace(data_root=root, captured_agents=lambda _: [])
    member = memberships.agent_view(view, to, for_write=True)
    meta = tablink.chat_meta(root, to)
    if (not member or project not in member.members or not meta or meta.get("agent_id") != to
            or meta.get("helper") or not meta.get("session_ref")):
        return False
    if to == owner:
        return True
    if not team_enabled(root):
        return False
    for seat in map(decode, rows.get("Participation", {}).values()):
        if seat["agent_id"] != to or seat["left_at"] or seat["session_ref"] != meta["session_ref"]:
            continue
        hub = decode(rows["Hub"][seat["hub_id"]])
        team = decode(rows["Team"][hub["team_id"]])
        if hub["purpose"] != "coordinate" or team["status"] == "archived" or project not in team["projects"]:
            continue
        if hub["role_ids"]:
            card = agent_roles.current_role(root, to, project, seat["session_ref"])
            if card.get("role") not in hub["role_ids"]:
                continue
        return True
    return False
