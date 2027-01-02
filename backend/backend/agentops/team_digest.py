"""The team in some thirty lines: who sits where, on what, and what waits. The whole journal view stays one flag away."""
from . import agent_card, contract as c, pool, requests, roles, team_messages
from .commands import read_own
from .store import Store

LINE = 120


def line(text: object) -> str:
    """The first line that says something, cut short."""
    first = next((row.strip() for row in str(text or "").splitlines() if row.strip()), "")
    return first if len(first) <= LINE else first[:LINE - 1] + "…"


def read(view, agent: str, body: dict) -> dict:
    """``read_own`` decides what this agent may see. This only says it briefly."""
    project = body["project"]
    full = read_own(view, agent, {"project": project, "session_id": body["session_id"], "overview": True,
                                  **({"team_id": body["team_id"]} if body.get("team_id") else {})})
    rows: dict[str, dict] = {row["id"]: row for row in full["objects"]}
    with Store.open(view.data_root, agent, view) as store:
        card = agent_card.card(view.data_root, agent, project, body["session_id"], store) if full["team_mode"] else {}
        seats = [row for row in rows.values() if row["type"] == "Participation"]
        held = {row["id"]: roles.visible(store, project, row["agent_id"], store.get(c.Participation, row["id"]).session_ref)
                for row in seats}
        order = pool.creation_order(store)
        slots = [slot(rows, row, held[row["id"]], order) for row in seats]
        actions = sorted({action for row in rows.values() if row["type"] == "Grant" and not row["revoked_at"]
                          for action in row["actions"]})
    answer = {
        "me": {"agent_id": agent, "slots": [row["slot"] for row in slots if row["agent_id"] == agent],
               **({"role": card} if card else {}), **({"may": actions} if actions else {})},
        "teams": [{"id": row["id"], "name": row["name"], "status": row["status"], "context_policy": row["context_policy"]}
                  for row in rows.values() if row["type"] == "Team"],
        "slots": slots,
        "reviews": [review(rows, row) for row in rows.values()
                    if row["type"] == "Request" and row["status"] in (*requests.OPEN, "escalated")],
        "waits": [wait for row in seats for wait in waits(rows, row)],
    }
    if full["registry"]:
        found = [row for row in rows.values() if row["type"] == "Resource"]
        answer["registry"] = {"resources": len(found), "review": sum(row["status"] == "review" for row in found)}
    if body.get("full"):
        answer["full"] = full
    return answer


def name_of(rows: dict, hub: str | None) -> str | None:
    return rows[hub]["name"] if hub in rows else hub


def slot(rows: dict, seat: dict, role, order: dict) -> dict:
    jobs = [row for row in rows.values() if row["type"] == "Assignment" and row["participation_id"] == seat["id"]
            and row["status"] not in c.ENDED]
    job = max(jobs, key=lambda row: order[row["id"]], default=None)
    facts = seat.get("overview") or {}
    place, head = facts.get("place") or {}, facts.get("head") or {}
    context = facts.get("context")
    shown = {
        "slot": name_of(rows, seat["hub_id"]), "agent_id": seat["agent_id"], "role": role.role_id if role else None,
        "status": job["status"] if job else "idle",
        "goal": line(rows[job["work_id"]]["goal"]) if job and job["work_id"] in rows else None,
        "branch": str(head.get("ref") or place.get("value") or "").removeprefix("refs/heads/") or None,
        "sha": head.get("value"),
        "context": context and {key: context[key] for key in ("tokens", "zone", "cache_cold")},
        "terminal": (facts.get("terminal") or {}).get("value"),
    }
    return {key: value for key, value in shown.items() if value is not None}


def review(rows: dict, row: dict) -> dict:
    return {"from": name_of(rows, row["from_hub"]), "to": name_of(rows, row["to_hub"]), "round": row["round"],
            "status": row["status"], "sha": row["revision"].get("sha"),
            **({"reason": row["reason"]} if row.get("reason") else {})}


def waits(rows: dict, seat: dict):
    facts = seat.get("overview") or {}
    who = name_of(rows, seat["hub_id"])
    for wait in facts.get("waiting", ()):
        address = wait["value"] or {}
        yield {"slot": who, "for": name_of(rows, address.get("id")), "since": wait["at"], "reason": wait.get("reason")}
    queue = facts.get("delivery") or {}
    if queue.get("value"):
        yield {"slot": who, "for": "delivery", "since": queue.get("oldest_at"), "reason": queue.get("reason"),
               "messages": queue["value"]}


#: What a worker and a critic need beside ``message`` and ``messages``.
MEMBER_TOOLS = ("team_status",)


def tools(view, agent: str, terminal: str) -> list[str] | None:
    """The team tools for one chat, or None for all of them. Only who is known to be led gets fewer: anybody else
    may be made a coordinator while the chat is open, and its list of tools is read once."""
    with Store.open(view.data_root, "operator", view) as store:
        seats = [seat for seat in store.all(c.Participation) if seat.agent_id == agent and not seat.left_at] if agent else []
        if any(store.get(c.Hub, seat.hub_id).purpose == "coordinate" for seat in seats):
            return None
        if agent and any(grant.agent_id == agent and not grant.revoked_at and {"graph", "spawn"} & set(grant.actions)
                         for grant in store.all(c.Grant)):
            return None
        launched = terminal and any(item.session_id == terminal and item.parameters.get("role_id") != "coordinator"
                                    and not item.parameters.get("grants") for item in store.all(c.Item))
        return list(MEMBER_TOOLS) if launched or any(team_messages.own_teams(store, agent) for _ in seats) else None
