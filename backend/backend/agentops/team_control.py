"""The rest of a team's arrangement in one tool: ``op`` names the step, its fields are flat.

Each step becomes the command the page sends, with the version as it is now. Who may do it is decided there."""
import json
import re

from fastapi import HTTPException

from .. import memberships, msgdeliver, tablink
from . import (access, commands, connections, context_use, contract as c, pool, registry, requests, slots, spawn, team_actions, team_messages)
from .store import Store, refuse
from .tools import CONTROL, CONTROL_GUIDE, RESOURCE_FIELDS

FOCUS_LIMIT = 400
#: The CLIs whose /compact takes words about what to keep.
FOCUSED = ("claude-code",)


def run(view, agent: str, body: dict, *, hub, api_url: str) -> dict:
    op = body.get("op")
    if not isinstance(op, str) or op not in CONTROL:
        raise HTTPException(422, f"Unknown op. Choose one of {', '.join(CONTROL)}")
    given = body.keys() - {"op", "project", "request_id", "agent_id", "session_id", "team_id", "expected_version"}
    # The page names who it showed in the place. An agent names the place alone.
    page = {"participation_id"} if agent == "operator" and op in ("stop", "compact") else set()
    unknown = sorted(given - CONTROL[op] - page)
    if unknown:
        raise HTTPException(422, f"{op} does not take {', '.join(unknown)}. It takes {', '.join(sorted(CONTROL[op])) or 'nothing'}")
    if op == "help":
        return {"help": CONTROL_GUIDE}
    for field in ("force", "off"):
        if type(body.get(field, False)) is not bool:
            raise HTTPException(422, f"{field} is true or false")
    team_actions.key_of(body)
    with Store.open(view.data_root, agent, view) as store:
        commands.check_actor(store, body)
    return HANDLERS[op](view, agent, body, hub=hub, api_url=api_url)


def send(view, agent: str, body: dict, operation: str, hub=None, **fields) -> dict:
    """The page's own command, under this call's request."""
    common = {key: body[key] for key in ("project", "request_id", "session_id") if key in body}
    return commands.run(view, agent, operation, common | fields, hub=hub)


def team_of(view, agent: str, body: dict) -> c.Team:
    with Store.open(view.data_root, agent, view) as store:
        return store.get(c.Team, team_actions.needed_team(store, body["project"], agent, body.get("team_id")))


def said(view, agent: str, body: dict, operation: str) -> dict | None:
    """The saved answer of this very request. The live version is part of what was sent, so it is not sent again."""
    with Store.open(view.data_root, agent, view) as store:
        saved = store._state.receipts.get((agent, operation, body["request_id"]))
    return json.loads(saved[1]) if saved else None


def change(view, agent: str, body: dict, *steps: dict, **fields) -> dict:
    """A change of the team's structure. A retry after a lost answer sends the version the first call saw."""
    if done := said(view, agent, body, "ops_graph"):
        return {"status": "done", "team_id": done["team_id"], "version": done["version"]}
    team = team_of(view, agent, body)
    row = send(view, agent, body, "ops_graph", team_id=team.id, expected_version=body.get("expected_version") or team.version,
               changes=list(steps), **fields)
    return {"status": "done", "team_id": row["team_id"], "version": row["version"]}


def need(body: dict, *fields: str) -> list:
    missing = [field for field in fields if body.get(field) in (None, "", [])]
    if missing:
        raise HTTPException(422, f"{body['op']} needs {', '.join(missing)}")
    return [body[field] for field in fields]


def stop(view, agent, body, *, hub, api_url):
    need(body, "slot")
    return team_actions.run_stop(view, agent, body, hub=hub)


def pool_add(view, agent, body, *, hub, api_url):
    """One more agent in an existing place. It takes the role of the place."""
    slot, = need(body, "slot")
    team = team_of(view, agent, body)
    project = body["project"]
    with Store.open(view.data_root, agent, view) as store:
        saved = team_actions.started(store, agent, body["request_id"])
        place = slots.find(store, project, slots.Named(slot), team_id=team.id)
        names = [item.name for item in store.all(c.Item) if item.hub_id == place.id] + [place.name]
        first = next((item for item in store.all(c.Item) if item.hub_id == place.id and item.stage == "ready"), None)
    if not saved:
        role = body.get("role") or (str(first.parameters["role_id"]) if first else
                                    "critic" if place.purpose == "review" else "worker")
        one = {"name": team_actions.free(place.name, names), "role": role,
               **{field: body[field] for field in ("goal", "model", "reasoning", "cli") if body.get(field)}}
        items = team_actions.prepared(view, agent, project, team.id, [one], fixed={"hub_id": place.id})
        result = spawn.run(view, agent, {"project": project, "team_id": team.id, "request_id": body["request_id"],
                                         "items": items}, hub=hub, api_url=api_url)
        saved = [row["id"] for row in result["items"]]
    return team_actions.answered(view, agent, project, saved)


def join(view, agent, body, **_):
    to, = need(body, "to")
    place = {"slot": body["slot"]} if body.get("slot") else {"name": body["name"]} if body.get("name") else {}
    return change(view, agent, body, {"op": "join", "to": to, **place})


def route(view, agent, body, *, hub, api_url):
    source, target = need(body, "slot", "to")
    kind = body.get("type") or "review"
    if not body.get("off"):
        return change(view, agent, body, {"op": "connect", "from_slot": source, "to": target, "type_id": kind})
    team = team_of(view, agent, body)
    with Store.open(view.data_root, agent, view) as store:
        ends = [slots.find(store, body["project"], slots.Named(name), team_id=team.id).id for name in (source, target)]
        edges = [edge.id for edge in store.all(c.Connection) if edge.enabled and [edge.from_hub, edge.to_hub] == ends
                 and edge.type_id == kind]
    if not edges:
        raise HTTPException(404, f"There is no {kind} route from {source} to {target}")
    return change(view, agent, body, *({"op": "disconnect", "connection_id": key} for key in edges))


def check_bot(view, agent, body, **_):
    """A command in the line of reviews. It runs before the critics on each submitted commit."""
    name, = need(body, "slot")
    project, team = body["project"], team_of(view, agent, body)
    argv, limit = body.get("argv"), body.get("timeout_s")
    if not body.get("off") and (not isinstance(argv, list) or not argv or any(
            not isinstance(part, str) or "\0" in part for part in argv) or not argv[0].strip()):
        raise HTTPException(422, "check_bot needs argv, a list of texts: the program and its arguments, without a shell")
    from .check_bot import LONGEST_S
    if limit is not None and (type(limit) is not int or not 1 <= limit <= LONGEST_S):
        raise HTTPException(422, f"timeout_s is a whole number of seconds up to {LONGEST_S}")
    with memberships.locked(view.data_root), Store.open(view.data_root, agent, view, write=True) as store:
        access.require(store, project, "graph", team_id=team.id)

        def apply():
            named = [hub for hub in store.all(c.Hub) if hub.team_id == team.id and slots.same(hub.name, name)]
            old = named[0] if named else None
            if old and old.purpose not in (team_messages.CHECK, team_messages.OFF):
                raise HTTPException(409, f"{old.name} is an agent's place. Give the check a name of its own")
            if body.get("off"):
                if not old:
                    raise HTTPException(404, f"No check named {name}")
                for request in store.all(c.Request):
                    if request.to_hub == old.id and request.status in requests.OPEN:
                        raise HTTPException(409, "A commit waits for this check. Let it finish first")
                saved = store.edit(old, "check off", argv=None, purpose=team_messages.OFF)
                return {"status": "done", "slot": saved.name, "check": "off"}
            fields = {"argv": argv, "timeout_s": limit, "purpose": team_messages.CHECK}
            saved = store.edit(old, "check", **fields) if old else store.add(
                c.Hub, "created", team_id=team.id, name=slots.claim(store, team.id, name.strip()),
                manager_id=connections.team_coordinator_hub(store, team.id), **fields)
            return {"status": "done", "slot": saved.name, "check": argv}

        return store.once("team_control", body, apply)


def manager(view, agent, body, **_):
    slot, over = need(body, "slot", "to")
    return change(view, agent, body, {"op": "manager", "slot": slot, "manager": over})


def role(view, agent, body, **_):
    """Give a role to the agent of a place, or to a chat by its ID."""
    key, = need(body, "role")
    if not (body.get("slot") or body.get("to")):
        raise HTTPException(422, "role needs slot or to")
    team = team_of(view, agent, body)
    with Store.open(view.data_root, agent, view) as store:
        to = body.get("to") or pool.seat_of(store, body["project"], slots.Named(body["slot"]), team_id=team.id).agent_id
    row = send(view, agent, body, "ops_access", to=to, role_id=key, team_id=team.id)
    return {"status": "done", "agent_id": to, "role": row["role_id"]}


def team(view, agent, body, *, hub, api_url):
    action, = need(body, "action")
    if action == "create":
        name, = need(body, "name")
        row = send(view, agent, body, "ops_graph", name=name, changes=[
            {"op": "hub", "key": "coordinator", "name": "coordinator", "purpose": "coordinate"},
            *([{"op": "join", "hub_id": "coordinator", "to": agent}] if agent != "operator" else [])])
        return {"status": "done", "team_id": row["team_id"], "version": row["version"]}
    if action == "rename":
        name, = need(body, "name")
        return change(view, agent, body, name=name)
    if action in ("add_project", "remove_project"):
        other, = need(body, "name")
        return change(view, agent, body, {"op": action, "project": other})
    if action in ("pause", "resume", "archive"):
        row = said(view, agent, body, "ops_team")
        if row is None:
            found = team_of(view, agent, body)
            row = send(view, agent, body, "ops_team", team_id=found.id, action=action,
                       expected_version=body.get("expected_version") or found.version)
        return {"status": row["status"], "team_id": row["team_id"], "version": row["version"]}
    raise HTTPException(422, "team takes action create, rename, pause, resume, archive, add_project or remove_project")


def resource(view, agent, body, *, hub, api_url):
    """Branches, copies and folders. The fields of each action are in the guide."""
    action, = need(body, "action")
    if action not in RESOURCE_FIELDS:
        raise HTTPException(422, f"resource takes action {', '.join(sorted(RESOURCE_FIELDS))}")
    fields = {key: body[key] for key in ({"slot", "to"} | RESOURCE_FIELDS[action]) & body.keys()}
    if body.get("team_id") and "team_id" in RESOURCE_FIELDS[action]:
        fields["team_id"] = body["team_id"]
    return send(view, agent, body, "ops_resource", hub, action=action, **fields)


def policy(view, agent, body, **_):
    """Set the two context bounds of a place, a team, or as the operator of the project."""
    try:
        bounds = c.ContextPolicy(green=body.get("context_green"), red=body.get("context_red"))
    except ValueError as exc:
        raise HTTPException(422, "context_green and context_red are token counts, the green one lower") from exc
    project = body["project"]
    with memberships.locked(view.data_root), Store.open(view.data_root, agent, view, write=True) as store:
        named = body.get("team_id") or body.get("slot") or agent != "operator"
        team_id = team_actions.needed_team(store, project, agent, body.get("team_id")) if named else None
        # The project's own bounds reach every team in it, so they are the operator's.
        if team_id:
            access.require(store, project, "graph", team_id=team_id)

        def apply():
            if body.get("slot"):
                place = slots.find(store, project, slots.Named(body["slot"]), team_id=team_id)
                store.edit(place, "context policy", context_policy=bounds)
                return {"status": "done", "slot": place.name, "context_policy": bounds.model_dump()}
            if team_id:
                row = store.edit(store.get(c.Team, team_id), "context policy", context_policy=bounds)
                return {"status": "done", "team_id": row.id, "version": row.version, "context_policy": bounds.model_dump()}
            old = registry.settings(store, project)
            if old:
                store.edit(old, "configured", context_policy=bounds)
            else:
                store.add(c.ProjectSettings, "configured", project=project, context_policy=bounds)
            return {"status": "done", "context_policy": bounds.model_dump()}

        return store.once("team_control", body, apply)


def compact(view, agent, body, **_):
    """Type /compact into the idle terminal of a place. Nothing waits: a busy one is refused now."""
    need(body, "slot")
    root, project = view.data_root, body["project"]
    focus = body.get("focus") or ""
    if not isinstance(focus, str) or len(focus) > FOCUS_LIMIT or re.search(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]", focus):
        raise HTTPException(422, f"focus is one line of at most {FOCUS_LIMIT} characters")
    with Store.open(root, agent, view) as store:
        team_id = team_actions.needed_team(store, project, agent, body.get("team_id"))
        access.require(store, project, "graph", team_id=team_id)
        seat = team_actions.seat_at(store, project, team_id, body["slot"], body.get("participation_id"))
        hub = store.get(c.Hub, seat.hub_id)
        if not pool.valid(store, project, seat):
            refuse(c.ErrorCode.NO_MEMBERSHIP, "Session unavailable in this project")
        bounds = context_use.policy(store, project, store.get(c.Team, team_id), hub)
    tool = str((tablink.chat_meta(root, seat.agent_id) or {}).get("tool") or "")
    reading = context_use.read(root, seat.agent_id, bounds, fresh=True)
    if reading and reading.cache_cold and not body.get("force"):
        raise HTTPException(409, {
            "reason": "The prompt cache is cold. A compact reads the whole chat again at full price",
            "detail": f"The prompt cache is cold: a compact reads {reading.tokens // 1000}k tokens again at full price. "
                      "Replacing the agent costs less. Use force to compact anyway."})
    if focus and tool not in FOCUSED:
        raise HTTPException(422, "Only Claude Code takes a focus. Leave it out here")
    sent, why = msgdeliver.type_command(root, seat.agent_id, "/compact" + (f" {focus.strip()}" if focus.strip() else ""))
    if sent is False:
        raise HTTPException(409, f"Not sent: {why or 'the terminal is not idle'}")
    return {"status": "sent" if sent else "unknown", "slot": hub.name, "agent_id": seat.agent_id,
            "context": reading and reading.wire()}


HANDLERS = {"stop": stop, "pool_add": pool_add, "join": join, "route": route, "check_bot": check_bot, "manager": manager,
            "compact": compact, "policy": policy, "role": role, "team": team, "resource": resource}
