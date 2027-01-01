"""One place for each participant. A place is a hub: its name stays while the participants change.

Several agents share a place only when somebody names an existing one."""
from fastapi import HTTPException

from .. import hookshared
from . import contract as c, reasons
from .store import refuse

#: What a new place is for, by the role it is made for. Any other role works.
PURPOSES = {"critic": "review", "coordinator": "coordinate"}

#: How the IDs of AgentOps begin. A name like one could stand for another record.
INTERNAL_IDS = tuple(c.PREFIXES.values())


class Named(str):
    """What a field for a place's name holds: an agent writes a name there, or an ID it has read. Any other text
    given for a place is an ID and nothing else, as the page's fields and the journal have it."""


def purpose(role_id: str) -> str:
    return PURPOSES.get(role_id, "work")


def same(left: str, right: str) -> bool:
    return hookshared.fold_lane(left) == hookshared.fold_lane(right)


def claim(store, team_id: str, value: str, *, besides: str | None = None, also=()) -> str:
    """The name, when nobody in the team has it. ``besides`` is the place that is being renamed, ``also`` the
    names this command gives out."""
    folded = hookshared.fold_lane(value)
    if hookshared.AGENT_ID_LOOSE_RE.match(folded) or folded.startswith(INTERNAL_IDS):
        raise HTTPException(422, reasons.text("slot_like_agent"))
    if any(same(value, other) for other in also) or any(
            hub.team_id == team_id and hub.id != besides and same(value, hub.name) for hub in store.all(c.Hub)):
        refuse(c.ErrorCode.REQUEST_CONFLICT, reasons.text("slot_taken", name=value), 409)
    return value


def free_name(store, team_id: str, role_id: str) -> str:
    """The first free name after the role: worker-1, worker-2. A team's coordinator needs no number."""
    taken = {hookshared.fold_lane(hub.name) for hub in store.all(c.Hub) if hub.team_id == team_id}
    if role_id == "coordinator" and role_id not in taken:
        return role_id
    base, number = role_id or "member", 1
    while hookshared.fold_lane(f"{base}-{number}") in taken:
        number += 1
    return f"{base}-{number}"


def create(store, team_id: str, role_id: str = "", *, name: str = "", for_what: str = "", role_ids: object = (),
           root: bool = False) -> c.Hub:
    """A new place. What is not said follows from the role. ``root``: nobody manages it, as the team's coordinator."""
    from .connections import team_coordinator_hub

    label = claim(store, team_id, name) if name else free_name(store, team_id, role_id)
    return store.add(c.Hub, "created", team_id=team_id, name=label, purpose=for_what or purpose(role_id),
                     role_ids=list(role_ids) if isinstance(role_ids, tuple) else role_ids,
                     manager_id=None if root else team_coordinator_hub(store, team_id))


def find(store, project: str, key: object, *, team_id: str | None = None, near: str | None = None) -> c.Hub:
    """The place by its ID, or for ``Named`` also by its name in the teams that work in this project. ``near`` is
    the team the command is about: its own place of that name comes first. Then a name that fits several teams is
    the one where the actor sits. Otherwise it is refused, never guessed."""
    if not isinstance(key, str) or not key.strip():
        raise HTTPException(422, "Name required")
    if not isinstance(key, Named):
        return store.get(c.Hub, key)
    found, named = store.find(c.Hub, key), called(store, project, key, team_id=team_id)
    if found:
        unlike(key, [hub for hub in named if hub.id != found.id])
        return found
    named = [hub for hub in named if hub.team_id == near] or named
    if len({hub.team_id for hub in named}) > 1:
        seated = {seat.hub_id for seat in store.all(c.Participation)
                  if seat.agent_id == store.actor and not seat.left_at}
        own = {hub.team_id for hub in store.all(c.Hub) if hub.id in seated}
        named = [hub for hub in named if hub.team_id in own] or named
    if not named:
        raise HTTPException(404, reasons.text("slot_not_found", name=key))
    unlike(key, named[1:])   # Two teams, or two places of one name from before names were unique.
    return named[0]


def called(store, project: str, key: str, *, team_id: str | None = None) -> list[c.Hub]:
    """The places of this name in the project's teams."""
    from . import access

    teams = {team.id for team in store.all(c.Team)
             if access.serves(team, project) and team_id in (None, team.id)}
    return [hub for hub in store.all(c.Hub) if hub.team_id in teams and same(hub.name, key.strip())]


def unlike(key: str, others) -> None:
    """Refuse a text that means another place as well. An old journal may hold a name that is another's ID."""
    if others:
        refuse(c.ErrorCode.REQUEST_CONFLICT, reasons.text("slot_ambiguous", name=key), 409)


#: The agent's fields for a place. The page's hold IDs.
FIELDS = frozenset({"to", "slot", "required_slots"})


def one_of(data: dict, *names: str):
    """The value under the one of these fields that was given: the agent's, which names a place, or the page's ID."""
    given = [name for name in names if data.get(name) not in (None, "")]
    if len(given) > 1:
        raise HTTPException(422, "Name the place once")
    if not given:
        return None
    value = data[given[0]]
    return naming(value) if given[0] in FIELDS else value


def naming(value):
    if isinstance(value, list):
        return [naming(one) for one in value]
    return Named(value) if isinstance(value, str) else value


def needed(data: dict, *names: str):
    """As ``one_of``, for a place the command cannot do without."""
    value = one_of(data, *names)
    if value is None:
        raise KeyError(names[0])     # Said as any other missing field.
    return value


#: How a graph change may name places, beside the page's fields.
ALIASES = {"slot": "hub_id", "from_slot": "from_hub", "to": "to_hub", "manager": "manager_id"}


def translated(change: dict) -> dict:
    """A change with the agent's names for its fields, as the same change with the page's."""
    op, result = change.get("op"), dict(change)
    for name, field in ALIASES.items():
        if name == "to" and op != "connect" or name not in change:
            continue
        if op == "availability":
            field = "participation_id"
        if field in change:
            raise HTTPException(422, "Name the place once")
        result[field] = naming(result.pop(name))
    return result
