"""A participant hears once about the work given, allowed, revised or stopped by someone else."""
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import HTTPException

from backend import app_settings, msgledger
from backend.agent_roles import SETTING
from backend.agentops import contract as c
from backend.agentops import commands, delivery, lifecycle, snapshot
from backend.agentops.store import Store
from tests.test_agentops_commands import page  # noqa: F401
from tests.test_agentops_lifecycle import change
from tests.test_agentops_org import ATLAS, NOVA, world  # noqa: F401
from tests.test_agentops_requests import REV, call, setup_team


def told(view):
    return [(r["to_agent"], r["text"].splitlines()) for r in msgledger.read_rows(view.data_root)]


def assign(view, seat, start="wait"):
    return call(view, "ops_work", "assign", action="create", participation_id=seat, goal="Vega", start=start)


def step(view, job, action, actor="operator", version=None, **fields):
    with Store.open(view.data_root, "operator", view) as store:
        version = store.get(c.Assignment, job["assignment"]).version if version is None else version
    return call(view, "ops_work", action + str(version), actor, action=action, assignment=job["assignment"],
                expected_version=version, **fields)


def line(job, text):
    return next(entry for entry in text if job["assignment"] in entry)


def test_each_command_is_told_once(world):  # noqa: F811
    _, seat = setup_team(world)
    job = assign(world, seat)
    assert [who for who, _ in told(world)] == [ATLAS]
    assert told(world)[0][1][0] == "Vega" and "wait for go" in line(job, told(world)[0][1])
    step(world, job, "accept", ATLAS)
    step(world, job, "go")
    assert len(told(world)) == 2 and line(job, told(world)[1][1]).endswith("Start now.")
    step(world, job, "start", ATLAS)
    step(world, job, "revise", version=1, revision=REV)
    assert len(told(world)) == 3 and REV["sha"] in "".join(told(world)[2][1])
    step(world, job, "cancel")
    assert len(told(world)) == 4 and "Stop this work" in line(job, told(world)[3][1])
    delivery.retry(world)
    assert len(told(world)) == 4


def test_a_go_before_the_first_message_joins_it(world):  # noqa: F811
    _, seat = setup_team(world)
    change(world, "pause")
    change(world, "resume")
    with patch.object(lifecycle, "record", side_effect=OSError("lost")):
        with pytest.raises(HTTPException):
            assign(world, seat)
        with Store.open(world.data_root, "operator", world) as store:
            job = {"assignment": store.all(c.Assignment)[0].id}
        with pytest.raises(HTTPException):
            step(world, job, "go")
    assert not told(world)
    delivery.retry(world)
    delivery.retry(world)
    assert len(told(world)) == 1 and line(job, told(world)[0][1]).endswith("Accept, then start now.")


def test_an_early_accept_keeps_the_go(world):  # noqa: F811
    _, seat = setup_team(world)
    with patch.object(lifecycle, "record", side_effect=OSError("lost")):
        with pytest.raises(HTTPException):
            assign(world, seat, start="go")
        with Store.open(world.data_root, "operator", world) as store:
            job = {"assignment": store.all(c.Assignment)[0].id}
        with pytest.raises(HTTPException):
            step(world, job, "accept", ATLAS)
    delivery.retry(world)
    assert len(told(world)) == 1 and line(job, told(world)[0][1]).endswith("Start now.")


def test_no_message_for_work_never_told_or_own_command(world):  # noqa: F811
    _, seat = setup_team(world)
    with patch.object(lifecycle, "record", side_effect=OSError("lost")):
        with pytest.raises(HTTPException):
            assign(world, seat)
        with Store.open(world.data_root, "operator", world) as store:
            job = {"assignment": store.all(c.Assignment)[0].id}
        with patch.object(delivery, "flush"):
            step(world, job, "cancel")
    delivery.retry(world)
    assert not told(world)
    second = call(world, "ops_work", "second", action="create", participation_id=seat, goal="Sol", start="go")
    step(world, second, "accept", ATLAS)
    step(world, second, "start", ATLAS)
    step(world, second, "revise", ATLAS, version=1, revision=REV)
    assert len(told(world)) == 1


def test_a_stopped_team_or_mode_holds_the_message(world):  # noqa: F811
    world.view_mtime = 1
    world.projects = [SimpleNamespace(code="app")]
    world.agents = lambda: [{"agent_id": agent, "project": "app"} for agent in (ATLAS, NOVA)]
    _, seat = setup_team(world)
    job = assign(world, seat)
    key = delivery.PREFIX + "assigned:" + job["assignment"]
    assert delivery.allowed(world.data_root, key, ATLAS) and not delivery.allowed(world.data_root, key, NOVA)
    change(world, "pause")
    assert not delivery.allowed(world.data_root, key, ATLAS) and not delivery.cancelled(world.data_root, key, ATLAS)
    team = next(a for i, a in snapshot.read(world, "app").actions.items() if i.startswith("aot_"))
    for action in ("spawn", "ops_work", "ops_request"):
        block = team.blocked[action]
        assert action not in team.allowed
        assert (block.reason, block.next_step) == ("Team is paused", "Resume the team first")
    step(world, job, "cancel")
    # A stop is told even while the team is paused, and the unread assignment is taken back.
    assert "Stop this work" in line(job, told(world)[-1][1])
    assert delivery.cancelled(world.data_root, key, ATLAS)
    app_settings.save(world.data_root, {SETTING: False})
    assert not delivery.allowed(world.data_root, delivery.PREFIX + "cancel:" + job["assignment"], ATLAS)


def test_history_from_before_the_notices_owes_only_what_is_still_unknown(world):  # noqa: F811
    _, seat = setup_team(world)

    def old_job(store, name, **fields):
        work = store.add(c.Work, "work", project="app", goal=name)
        return work, store.add(c.Assignment, "assigned", participation_id=seat, work_id=work.id, start="wait",
                               status="sent", **fields)

    with Store.open(world.data_root, "operator", world, write=True) as store:
        _, waiting = old_job(store, "Vega")
        _, stopped = old_job(store, "Sol")
        work, running = old_job(store, "Sirius")
    with Store.open(world.data_root, ATLAS, world, write=True) as store:
        stopped = store.edit(stopped, "accepted", status="accepted")
        running = store.edit(running, "accepted", status="accepted")
        running = store.edit(running, "started", status="started", go_at=c.timestamp())
    with Store.open(world.data_root, "operator", world, write=True) as store:
        store.edit(stopped, "cancelled", status="cancelled")
        store.edit(work, "revision", revision=REV)
    delivery.retry(world)
    assert [text[0] for _, text in told(world)] == ["Vega"] and waiting.id in told(world)[0][1][2]


def test_the_page_offers_exactly_the_steps_the_command_accepts(world):  # noqa: F811
    world.view_mtime = 1
    world.projects = [SimpleNamespace(code="app")]
    world.agents = lambda: [{"agent_id": agent, "project": "app"} for agent in (ATLAS, NOVA)]
    ids, seat = setup_team(world)

    def shown(job):
        options = snapshot.read(world, "app").actions.get(job["assignment"], c.Actions())
        return set(options.allowed), {k: v.reason for k, v in options.blocked.items()}

    job = assign(world, seat)
    assert shown(job) == ({"go", "cancel"}, {})
    # An agent reads only what they may do, not a refusal for every assignment.
    own = commands.read_own(world, ATLAS, {"project": "app", "session_id": "Atlas"})
    assert job["assignment"] not in own["actions"]
    step(world, job, "go")
    assert shown(job) == ({"cancel"}, {"go": "Already allowed to start"})
    with pytest.raises(HTTPException) as error:
        step(world, job, "go")
    assert error.value.detail["reason"] == "Already allowed to start"
    step(world, job, "accept", ATLAS)
    step(world, job, "start", ATLAS)
    step(world, job, "revise", ATLAS, version=1, revision=REV)
    call(world, "ops_request", "review", ATLAS, work=job["work"], assignment=job["assignment"], expected_version=2,
         revision=REV, from_hub=ids["Vega"], to_hub=ids["Sol"], connection_id=ids["edge"])
    allowed, blocked = shown(job)
    assert not allowed and blocked["cancel"] == "Withdraw open requests before closing the assignment"
    with pytest.raises(HTTPException) as error:
        step(world, job, "cancel")
    assert error.value.detail["reason"] == blocked["cancel"]
    other = assign_again(world, seat)
    change(world, "pause")
    allowed, blocked = shown(other)
    assert allowed == {"cancel"} and blocked == {"go": "Team is paused"}
    step(world, other, "cancel")
    assert shown(other) == (set(), {})


def assign_again(view, seat):
    return call(view, "ops_work", "again", action="create", participation_id=seat, goal="Sol")


def delivered(view, job):
    with Store.open(view.data_root, "operator", view, write=True) as store:
        return store.edit(store.get(c.Assignment, job["assignment"]), "delivered", status="delivered")


@pytest.mark.parametrize(("action", "actor", "status"), [
    ("accept", ATLAS, "accepted"), ("go", "operator", "delivered"), ("cancel", "operator", "cancelled")])
def test_a_decision_counts_over_a_delivery_mark(world, action, actor, status):  # noqa: F811
    """They read version 1, Slightly Parallel marks the assignment delivered, and the answer still counts."""
    _, seat = setup_team(world)
    job = assign(world, seat)
    assert delivered(world, job).version == 2
    done = step(world, job, action, actor, version=1)
    assert (done["status"], done["version"]) == (status, 3)


@pytest.mark.parametrize("change_made", ["go", "cancel"])
def test_any_other_change_must_be_seen_first(world, change_made):  # noqa: F811
    _, seat = setup_team(world)
    job = assign(world, seat)
    delivered(world, job)
    step(world, job, change_made)
    with pytest.raises(HTTPException) as refused:
        step(world, job, "accept", ATLAS, version=1)
    assert refused.value.status_code == 409
    if change_made == "go":  # A cancelled one is refused before its version is compared.
        assert refused.value.detail["changed"] == ["delivered", "go"]


def test_a_handed_over_assignment_and_an_unread_one_are_refused(world):  # noqa: F811
    _, seat = setup_team(world)
    job = assign(world, seat)
    delivered(world, job)
    with pytest.raises(HTTPException):
        call(world, "ops_work", "unread", ATLAS, action="accept", assignment=job["assignment"], expected_version=None)
    call(world, "ops_replace", "swap", participation_id=seat, expected_version=1, to=NOVA, transfer=False)
    with pytest.raises(HTTPException) as refused:
        step(world, job, "accept", ATLAS, version=1)
    assert refused.value.status_code in (403, 409)
