"""How full the context of each participant is, and the two bounds its team set for it.

Read from what the capture hooks wrote (usagelib), never from a terminal. A chat without a recorded
turn has no reading at all: that is not a green one."""
import time
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

from .. import chatstore, clocktime, memberships, usagelib, usagewarn
from . import contract as c, pool

#: The prompt cache of a chat that asked for an hour is gone after it. A shorter one is always rebuilt, so
#: nobody is warned about it.
CACHE_TTL = "1h"


def policy(store, project: str, team: c.Team | None = None, hub: c.Hub | None = None) -> c.ContextPolicy:
    """The bounds in force: the place's own, else the team's, else the project's, else the defaults."""
    settings = next((row for row in store.all(c.ProjectSettings) if row.project == project), None)
    return next((row.context_policy for row in (hub, team, settings) if row and row.context_policy), c.ContextPolicy())


def scaled(bounds: c.ContextPolicy, window: int | None) -> c.ContextPolicy:
    """The bounds are said for a window of a million tokens. A smaller one keeps their shares. An unknown one
    changes nothing: taken for 200k, as usagewarn guesses, a chat would be warned of a context a tenth full."""
    if window is None or window >= usagewarn.BIG_WINDOW:
        return bounds
    green = max(1, bounds.green * window // usagewarn.BIG_WINDOW)
    return c.ContextPolicy(green=green, red=max(green + 1, bounds.red * window // usagewarn.BIG_WINDOW))


def zone(tokens: int, bounds: c.ContextPolicy) -> c.Zone:
    return "red" if tokens >= bounds.red else "yellow" if tokens >= bounds.green else "green"


def cold(ttl: str, last_at: datetime | None, now: datetime) -> bool:
    return ttl == CACHE_TTL and last_at is not None and (now - last_at).total_seconds() > usagelib._ttl_s(ttl)


class Reading(NamedTuple):
    tokens: int
    green: int
    red: int
    zone: c.Zone
    cache_cold: bool
    last_turn_at: str | None
    compacted: int      # How often the context was compacted. Each time starts the count of warnings over.

    def wire(self) -> c.Fields:
        fields = self._asdict()
        fields.pop("compacted")
        return fields


class Turn(NamedTuple):
    """What the files say, before any bounds."""
    tokens: int
    ttl: str
    at: datetime | None
    window: int | None
    compacted: int


def last_turn(root: Path, agent_id: str) -> Turn | None:
    found = next(iter(chatstore.folders_of(root, agent_id, has=usagelib.USAGE_FILE)), None)
    if found is None:
        return None
    folder = found[1]
    turns = usagelib.chat_usage(folder / usagelib.USAGE_FILE)["turns"]
    spoken = [n for n in sorted(turns) if turns[n]["last"]]
    if not spoken:
        return None
    newest = turns[spoken[-1]]
    ttl = next((turns[n]["last_ttl"] for n in reversed(spoken) if turns[n]["last_ttl"]), "")
    return Turn(usagelib._context_tokens(newest), ttl, clocktime.parse(newest["last"]["at"]), usagewarn.reported_window(usagelib, root, folder),
                sum(bool(turns[n]["compacted"]) for n in spoken))


#: The message tick reads every participant's files each few seconds. A page takes what it read: each file call
#: of a page waits for a busy server (test_agentops_cost.py).
KEPT_S = 10.0
_kept: dict[tuple[str, str], tuple[float, Turn | None]] = {}


def read(root: Path, agent_id: str, bounds: c.ContextPolicy, *, fresh: bool = False) -> Reading | None:
    """The reading after the chat's last recorded turn, or None when there is none."""
    key, now = (str(root), agent_id), time.monotonic()
    kept = _kept.get(key)
    if fresh or kept is None or now - kept[0] > KEPT_S:
        kept = _kept[key] = now, last_turn(root, agent_id)
    turn = kept[1]
    if turn is None:
        return None
    limits = scaled(bounds, turn.window)
    return Reading(turn.tokens, limits.green, limits.red, zone(turn.tokens, limits),
                   cold(turn.ttl, turn.at, clocktime.now()), turn.at.isoformat() if turn.at else None, turn.compacted)


def shown(store, project: str, objects: list) -> list:
    """Each team and the project's settings with the bounds in force there, inherited ones included."""
    for row in objects:
        if row["type"] == "Team":
            row["context_policy"] = policy(store, project, store.get(c.Team, row["id"])).model_dump()
        elif row["type"] == "ProjectSettings":
            row["context_policy"] = policy(store, project).model_dump()
    return objects


# -- one soft message to the coordinator when a place enters a zone --------------

def _key(seat: c.Participation, compacted: int, entered: c.Zone) -> str:
    return f"ao:context:{seat.id}:{compacted}:{entered}"


def places(store) -> list[tuple]:
    """Each occupied place of a live team with its coordinator and bounds."""
    hubs = {hub.id: hub for hub in store.all(c.Hub)}
    teams = {team.id: team for team in store.all(c.Team) if team.status == "active"}
    leads, found = {}, []
    for hub, team in pool.coordinating_hubs(store):
        if not hub.manager_id:
            for project in team.projects:
                if seats := pool.eligible(store, project, hub):
                    leads.setdefault((team.id, project), seats[0].agent_id)
    for seat in store.all(c.Participation):
        team = teams.get(hubs[seat.hub_id].team_id)
        scope = team and pool.present(store, team, seat)
        if seat.left_at or not scope or (team.id, scope) not in leads:
            continue
        found.append((seat, hubs[seat.hub_id], scope, leads[team.id, scope], policy(store, scope, team, hubs[seat.hub_id])))
    return found


def _owed(told, seat, reading: Reading | None) -> str:
    """The key of the message this reading still owes, or nothing. Red told first leaves nothing to say of yellow."""
    if reading is None or reading.zone == "green":
        return ""
    later = ("red",) if reading.zone == "red" else ("yellow", "red")
    return "" if any(_key(seat, reading.compacted, one) in told for one in later) else _key(
        seat, reading.compacted, reading.zone)


def notify(view, seated: list[tuple], told) -> None:
    """Called by the message tick with what it saw: the places, and the keys of the messages sent before. The
    chats' files are read outside the journal's lock."""
    from . import lifecycle
    from .mode import team_enabled
    from .store import Store

    root = view.data_root
    readings = {seat.id: read(root, seat.agent_id, bounds, fresh=True) for seat, _, _, _, bounds in seated}
    if not any(_owed(told, seat, readings[seat.id]) for seat, *_ in seated):
        return
    with memberships.locked(root), Store.open(root, "operator", view, write=True) as store:
        if not team_enabled(root):
            return
        for seat, hub, scope, lead, _ in places(store):
            reading = readings.get(seat.id)
            if reading and (key := _owed(store._state.notified, seat, reading)):
                lifecycle.record(store, scope, lead, message(hub, reading), key, delivery="soft")


def message(hub: c.Hub, reading: Reading) -> str:
    bound = reading.red if reading.zone == "red" else reading.green
    advice = "Compact or replace it before new work." if reading.zone == "red" else "Plan a compact or a replacement."
    return (f"{hub.name}: context {reading.tokens // 1000}k tokens, past the {reading.zone} bound of "
            f"{bound // 1000}k. {advice}")
