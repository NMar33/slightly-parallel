"""Read pinned cards from a committed command. Also runs in the stdlib-only hook."""
import json

from .journal import journal


def assigned(root, agent_id, session, store=None):
    path = root / "agentops" / "commands.csv"
    if not path.is_file():
        return None
    state = store._state if store is not None else journal(path).current()
    for raw in state.latest.get("AgentRole", {}).values():
        assignment = json.loads(raw)
        if assignment["agent_id"] != agent_id or assignment["session_ref"] != session:
            continue
        key = assignment.get("role_id") or ""
        if not key:
            return None
        card = None
        if key in state.latest.get("Role", {}):
            card = json.loads(state.latest["Role"][key])
        return assignment, card
    return None


def place(root, agent_id, session, store=None):
    """The place and the team of this session, by name. Empty outside a live team."""
    state = store._state if store is not None else journal(root / "agentops" / "commands.csv").current()
    for raw in state.latest.get("Participation", {}).values():
        seat = json.loads(raw)
        if seat["agent_id"] == agent_id and seat.get("session_ref") == session and not seat.get("left_at"):
            hub = json.loads(state.latest["Hub"][seat["hub_id"]])
            team = json.loads(state.latest["Team"][hub["team_id"]])
            if team.get("status") != "archived":
                return {"slot": hub["name"], "team": team["name"]}
    return {}


def holders(store):
    return {row["agent_id"] for raw in store._state.latest.get("AgentRole", {}).values()
            if (row := json.loads(raw)).get("role_id")}


def lines(value):
    """One instruction or a list of them. Anything else says nothing."""
    values = (value,) if isinstance(value, str) else value if isinstance(value, (list, tuple)) else ()
    return tuple(v for v in values if isinstance(v, str))


def render(key, fields, overrides, rules):
    combined = {**fields, **overrides}
    result = {"role": key, "rules": rules, "name": fields["name"]}
    for field in ("purpose", "contacts", "engine", "origin", "start"):
        value = combined.get(field)
        result[field] = value if isinstance(value, str) else ""
    for field in ("duties", "boundaries"):
        result[field] = lines(combined.get(field))
    # An override replaces the role's field. These come after it, so the role's own instructions stay current.
    result["duties"] += tuple(v for v in lines(overrides.get("added_duties")) if v.strip())
    return result
