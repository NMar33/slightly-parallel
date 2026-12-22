"""A participant hears once about the work given, allowed, revised or stopped by someone else."""
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import HTTPException

from backend import app_settings, msgledger
from backend.agent_roles import SETTING
from backend.agentops import contract as c
from backend.agentops import delivery, lifecycle, snapshot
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
    block = next(a.blocked["spawn"] for i, a in snapshot.read(world, "app").actions.items() if i.startswith("aot_"))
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
