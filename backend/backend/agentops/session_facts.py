"""Keep chat capture separate from an explicit terminal observation."""
from .. import clocktime, project_dir
from . import access, contract as c, terminal_cwd


def capture(meta: dict, members) -> dict:
    turn, stamp = meta.get("message_count"), meta.get("last_active")
    project = meta.get("project")
    if (type(turn) is not int or turn <= 0 or meta.get("pending_turn") is not None
            or meta.get("last_ping_turn") == turn or not isinstance(stamp, str)
            or "T" not in stamp or stamp != meta.get("last_answer_at")
            or not isinstance(project, str) or project not in members):
        return {}
    # A missing answer can still close a turn and advance both timestamps.
    closes = meta.get("synthetic_closes", [])
    warnings = meta.get("capture_warnings", [])
    if (meta.get("pending_chat_gap") or not isinstance(closes, list) or not isinstance(warnings, list)
            or any(not isinstance(row, dict) or row.get("turn") == turn for row in closes)
            or any(not isinstance(line, str) or line.startswith(f"Turn {turn}:") for line in warnings)):
        return {}
    try:
        at = clocktime.parse(stamp)
    except (OSError, OverflowError, ValueError):
        return {}
    if not at:
        return {}
    return {"last_write_at": at, "last_write_source": "capture", "last_write_project": project}


def affected(store, agent):
    hubs = {p.hub_id for p in access.active_seats(store, agent.agent_id, agent.session_ref)}
    teams = {store.get(c.Hub, key).team_id for key in hubs}
    return [store.get(c.Team, key) for key in sorted(teams)]


def session_for(view, project, agent, sid, hub=None, teams=None) -> c.Session | None:
    cwd = working = None
    if hub is not None:
        cwd = terminal_cwd.observed(view.data_root, hub, sid, agent.agent_id)
        if cwd:
            try:
                working = project_dir.resolve_project(view.data_root, cwd, unique=True)
            except UnicodeError:
                working = None
    # Recheck after the observation so a revoked or rebound session disappears.
    binding = access.member_binding(view, agent.agent_id, project)
    if not binding:
        return None
    meta, members = binding
    if meta["session_ref"] != agent.session_ref:
        return None
    affected_teams = None
    if teams is not None:
        affected_teams = [c.AffectedTeam(team_id=t.id, name=t.name, project=code)
                          for t in teams if t.status != "archived"
                          for code in sorted(set(t.projects).intersection(members))]
    return c.Session(session_id=sid, affected_teams=affected_teams, agent_id=agent.agent_id, cli=meta.get("tool") or "unknown",
                     model=meta.get("model"), cwd=cwd, working_project=working if working in members else None,
                     **capture(meta, members))
