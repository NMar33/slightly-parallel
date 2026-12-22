"""Who receives the answer of a review: whoever holds the work it was asked for."""
import json

import pytest

from backend import msgledger
from backend.agentops import commands, delivery
from backend.agentops import contract as c
from backend.agentops.store import Store
from tests.test_agentops_org import ATLAS, NOVA, world  # noqa: F401
from tests.test_agentops_requests import REV, call, prepare, setup_team

VEGA, SOL, LEAD = "ag-00000005", "ag-00000006", "ag-00000007"


@pytest.fixture
def team(world):  # noqa: F811
    """ATLAS holds the work. VEGA sits beside it in the same hub, and is free: a careless choice takes VEGA."""
    for agent, name in ((VEGA, "Vega"), (SOL, "Sol"), (LEAD, "Lead")):
        folder = world.data_root / "projects" / "app" / "chats" / agent
        folder.mkdir()
        (folder / "meta.json").write_text(json.dumps({
            "agent_id": agent, "project": "app", "session_ref": name, "name": name, "tool": "codex"}), encoding="utf-8")
    ids, seat = setup_team(world)
    with Store.open(world.data_root, "operator", world, write=True) as store:
        hub = store.get(c.Hub, ids["Vega"])
        store.add(c.Participation, "join", agent_id=VEGA, session_ref="Vega", hub_id=hub.id,
                  joined_at=c.timestamp(), availability="available")
    return world, ids, seat, prepare(world, ids, seat, "Atlas")


def review(view, data, sender):
    return call(view, "ops_request", "review", sender, **data)


def answer(view, request, outcome="changes", run=commands.run):
    for action in ("accept", "start", "result"):
        body = {"request_id": action, "project": "app", "session_id": "Nova", "request": request["request"],
                "attempt": request["attempt"], "round": 1, "revision": REV, "action": action,
                "evidence": "Findings", "outcome": outcome, "findings": ["Fix the name"]}
        run(view, NOVA, "ops_result", body)


def told(view, request):
    return [row["to_agent"] for row in msgledger.read_rows(view.data_root)
            if row["from_agent"] == NOVA and request["request"] in row["text"]]


@pytest.mark.parametrize("sender", ["operator", ATLAS])
@pytest.mark.parametrize("outcome", ["changes", "pass"])
def test_the_answer_goes_to_the_holder_of_the_assignment(team, sender, outcome):
    view, _, _, data = team
    request = review(view, data, sender)
    answer(view, request, outcome)
    assert told(view, request) == [ATLAS]


@pytest.mark.parametrize("when", ["before the answer", "before its delivery"])
def test_the_answer_follows_a_replacement(team, when):
    view, _, seat, data = team
    request = review(view, data, "operator")
    if when == "before its delivery":
        answer(view, request, run=commands.execute)  # Saved, and not told to anybody yet.
        assert not told(view, request)
    call(view, "ops_replace", "swap", participation_id=seat, expected_version=1, to=SOL, transfer=False)
    if when == "before the answer":
        answer(view, request)
    delivery.flush(view, "app")
    assert told(view, request) == [SOL]


@pytest.mark.parametrize("managed", [True, False])
def test_without_a_holder_the_coordinator_is_told(team, managed):
    view, ids, seat, data = team
    request = review(view, data, "operator")
    with Store.open(view.data_root, "operator", view, write=True) as store:
        hub = store.get(c.Hub, ids["Vega"])
        if managed:
            head = store.add(c.Hub, "hub", team_id=hub.team_id, name="Head", purpose="coordinate")
            store.add(c.Participation, "join", agent_id=LEAD, session_ref="Lead", hub_id=head.id, joined_at=c.timestamp())
            store.edit(hub, "managed", manager_id=head.id)
        store.edit(store.get(c.Participation, seat), "left", left_at=c.timestamp())
    answer(view, request)
    assert told(view, request) == [LEAD if managed else VEGA]
    row = next(row for row in msgledger.read_rows(view.data_root) if row["from_agent"] == NOVA)
    assert "holds this assignment now" in row["text"].splitlines()[0]
