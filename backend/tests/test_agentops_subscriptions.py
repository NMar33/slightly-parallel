"""A subscription delivers what it names, the way it says, and nothing it cannot do."""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from backend import msgledger
from backend.agentops import contract as c, delivery, snapshot
from backend.agentops.store import Store
from tests.test_agentops_org import ATLAS, NOVA, world  # noqa: F401
from tests.test_agentops_requests import REV, call, prepare, setup_team


@pytest.fixture
def team(world):  # noqa: F811
    """Atlas works, Nova reviews, and the coordinator's hub has Atlas's seat for the subscriptions."""
    world.view_mtime = 1
    world.projects = [SimpleNamespace(code="app")]
    world.agents = lambda: [{"agent_id": agent, "project": "app"} for agent in (ATLAS, NOVA)]
    ids, seat = setup_team(world)

    def edit(key, *changes):
        with Store.open(world.data_root, "operator", world) as store:
            saved, = store.all(c.Team)
        return call(world, "ops_graph", key, team_id=saved.id, expected_version=saved.version, changes=list(changes))

    def subscribe(key, events, **how):
        return edit(key, {"op": "subscribe", "key": key, "recipient": {"kind": "agent", "id": NOVA}, "events": events,
                          **how})["ids"][key]

    return SimpleNamespace(view=world, ids=ids, seat=seat, edit=edit, subscribe=subscribe)


def review(team, key, outcome, **job):
    asked = call(team.view, "ops_request", key, ATLAS, **job)
    fields = dict(request=asked["request"], attempt=asked["attempt"], round=asked["round"], revision=REV)
    call(team.view, "ops_result", key + "-accept", NOVA, action="accept", **fields)
    call(team.view, "ops_result", key + "-start", NOVA, action="start", **fields)
    found = {} if outcome == "pass" else {"findings": ["search"]}
    call(team.view, "ops_result", key + "-end", NOVA, action="result", outcome=outcome, evidence="Sol", **fields, **found)
    delivery.flush(team.view, "app")
    return asked["request"]


def told(team, key):
    """The delivery mode of the message with this return key, or None."""
    row = msgledger.find_return(team.view.data_root, key)
    if not row:
        return None
    with msgledger.transaction(team.view.data_root) as db:
        saved = db.execute("SELECT * FROM messages WHERE id=?", (row["id"],)).fetchone()
        return msgledger._delivery_mode(saved)[0]


def test_each_subscription_is_delivered_its_own_way(team):
    quiet = team.subscribe("quiet", ["completed"])
    awake = team.subscribe("awake", ["completed"], delivery="normal")
    other = team.subscribe("other", ["escalated"])
    request = review(team, "review", "pass", **prepare(team.view, team.ids, team.seat, "Vega"))
    # Without a named mode a subscription waits for the next natural read.
    assert (told(team, f"ao:{quiet}:{request}"), told(team, f"ao:{awake}:{request}")) == ("soft", "normal")
    assert told(team, f"ao:{other}:{request}") is None
    assert told(team, f"ao:response:{request}") == "normal"


def test_checks_passed_waits_for_every_required_review(team):
    watch = team.subscribe("watch", ["checks_passed"])
    job = prepare(team.view, team.ids, team.seat, "Vega")
    free = review(team, "free", "pass", **job)
    assert told(team, f"ao:{watch}:checks_passed:{free}") is None  # The work names no required hub.
    done = call(team.view, "ops_work", "Astra", action="create", participation_id=team.seat, goal="Astra", start="go",
                revision=REV, required_hubs=[team.ids["Sol"]])
    for version, action in enumerate(("accept", "start"), 1):
        call(team.view, "ops_work", "Astra" + action, ATLAS, action=action, assignment=done["assignment"], expected_version=version)
    second = job | {"work": done["work"], "assignment": done["assignment"]}
    first = review(team, "findings", "changes", **second)
    assert told(team, f"ao:{watch}:checks_passed:{first}") is None
    last = review(team, "again", "pass", **second)
    assert told(team, f"ao:{watch}:checks_passed:{last}") == "soft"
    assert "all required reviews passed" in msgledger.find_return(team.view.data_root, f"ao:{watch}:checks_passed:{last}")["text"]
    delivery.flush(team.view, "app")
    assert len([r for r in msgledger.read_rows(team.view.data_root) if "all required reviews passed" in r["text"]]) == 1


@pytest.mark.parametrize(("how", "status", "code"), [
    ({"events": ["finished"]}, 422, "choose_subscription_events"),
    ({"events": []}, 422, "choose_subscription_events"),
    ({"events": ["completed"], "delivery": "hard"}, 403, "subscription_without_hard")])
def test_what_cannot_be_delivered_is_refused(team, how, status, code):
    from backend.agentops import reasons

    with pytest.raises(HTTPException) as refused:
        team.subscribe("odd", **how)
    said = refused.value.detail
    assert refused.value.status_code == status
    assert reasons.of(said["reason"] if isinstance(said, dict) else said)["reason_code"] == code


def test_an_older_hard_subscription_still_arrives(team):
    with Store.open(team.view.data_root, "operator", team.view, write=True) as store:
        saved, = store.all(c.Team)
        old = store.add(c.Subscription, "subscribed", recipient=c.Address(kind="agent", id=NOVA), delivery="hard",
                        scope=c.Scope(projects=["app"], team_ids=[saved.id]), events=["completed", "finished"])
    request = review(team, "review", "pass", **prepare(team.view, team.ids, team.seat, "Vega"))
    assert told(team, f"ao:{old.id}:{request}") == "normal"


def test_an_unaccepted_assignment_says_so(team):
    def jobs():
        return {row["id"]: row["untaken"] for row in snapshot.read(team.view, "app").objects if row["type"] == "Assignment"}

    taken = prepare(team.view, team.ids, team.seat, "Vega")["assignment"]
    sent = call(team.view, "ops_work", "Sol", action="create", participation_id=team.seat, goal="Sol")["assignment"]
    assert jobs() == {taken: False, sent: True}
